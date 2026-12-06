"""Step 4 tests: 4-arm E2E execution, all metrics (AT-10), SIGKILL crash reconcile (AT-13)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
)
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler, reconcile_on_startup
from orchestrator.state_machine import RunExecutionHooks, RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _make_base_snapshot(base_dir: Path, task_id: str) -> tuple[Path, Path, Path]:
    src_repo = base_dir / "src_repo"
    src_repo.mkdir(parents=True)
    (src_repo / "src").mkdir()
    (src_repo / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (src_repo / "tests").mkdir()
    (src_repo / "tests" / "BasicTests.cs").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(src_repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(src_repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "commit", "-m", "base"], check=True, capture_output=True)

    snaps = base_dir / "snapshots"
    tar_path = build_stripped_tarball(src_repo, "HEAD", snaps / f"{task_id}.tar")

    spec_path = base_dir / f"{task_id}_spec.md"
    spec_path.write_text("Fix Solver.cs so it contains FIXED.\n", encoding="utf-8")

    profile_path = base_dir / f"{task_id}_ci.yaml"
    profile_path.write_text(
        yaml.safe_dump(
            {
                "task_id": task_id,
                "environment": {},
                "container_options": {"network": "none", "memory_limit_gib": 6.0},
                "steps": [
                    {"name": "Mock build & test", "command": "grep -q FIXED src/Solver.cs"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return snaps, spec_path, profile_path


class TestStep4StateMachineSchedulerReconcile(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.snaps, self.spec_path, self.profile_path = _make_base_snapshot(self.base, "CAL-01")
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / "CAL-01"),
            )
        )
        self.freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_four_arms_e2e_and_at10_all_metrics_recorded(self) -> None:
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        g2_review_counter = {"count": 0}

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.iteration_no == 1 and req.run_id.endswith("-g2"):
                # G2 iter 1: passes Gate 1, then Gate 2 requests changes; iter 2 approved
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED_V1\n"},
                    prompt_tokens=1000,
                    completion_tokens=200,
                    gpu_occupancy_sec=1.5,
                )
            if req.worker_slot == "qwen4-slot-2":
                # Second slot produces slightly longer valid patch (becomes DISCARDED_BY_SELECTOR)
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n// extra comment line\n// line 2\n"},
                    prompt_tokens=1100,
                    completion_tokens=250,
                    gpu_occupancy_sec=1.8,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=900,
                completion_tokens=180,
                gpu_occupancy_sec=1.2,
            )

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            g2_review_counter["count"] += 1
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            if run_id.endswith("-g2") and cand.iteration_no == 1:
                decision = "REQUEST_CHANGES"
            else:
                decision = "APPROVE"
            body = (
                "```yaml\n"
                "schema_version: \"v1\"\n"
                f"review_request_id: \"{req_id}\"\n"
                f"target_candidate_id: \"{cand.candidate_id}\"\n"
                f"target_patch_sha256: \"{cand.patch_sha256}\"\n"
                "reviewer_model_id: \"gemini-task-agent\"\n"
                f"decision: \"{decision}\"\n"
                "confidence: \"high\"\n"
                "findings: []\n"
                "unresolved_questions: []\n"
                "token_usage:\n"
                "  prompt_tokens: 500\n"
                "  completion_tokens: 120\n"
                "```\n"
            )
            return [
                RemoteComment(
                    comment_id=f"mock-rev-{g2_review_counter['count']}",
                    author="gemini-task-agent",
                    body=body,
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="a" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-01"])
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 4)

        by_arm = {r.arm: r for r in completed}
        for arm in Arm:
            r = by_arm[arm.value]
            self.assertEqual(r.state, RunState.COMPLETED_AGENT_PHASE.value)
            self.assertEqual(r.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
            self.assertGreater(r.wall_time_sec, 0.0)
            self.assertGreater(r.gpu_occupancy_sec, 0.0)
            self.assertGreater(r.local_prompt_tokens, 0)
            self.assertGreater(r.local_completion_tokens, 0)
            # Claim JSON exists and matches schema_version claim-v1
            claim_file = self.sync.ledger_repo_dir / "claims" / f"{r.run_id}.json"
            self.assertTrue(claim_file.exists())
            claim = json.loads(claim_file.read_text(encoding="utf-8"))
            self.assertEqual(claim["schema_version"], "claim-v1")
            self.assertEqual(claim["agent_verdict"], "CLAIMED_VERIFIED")
            self.assertIsNone(claim["independent_verdict"])

        # G2 had 1 retry (iter 1 REJECTED_BY_GATE2 -> iter 2 SELECTED_FINAL)
        g2_run = by_arm[Arm.G2_SINGLE_WITH_CLOUD.value]
        self.assertEqual(g2_run.retry_count, 1)
        self.assertEqual(g2_run.cloud_prompt_tokens, 1000)
        self.assertEqual(g2_run.cloud_completion_tokens, 240)
        g2_cands = self.db.list_candidates_for_run(g2_run.run_id)
        self.assertEqual(
            [c.disposition for c in g2_cands],
            [CandidateDisposition.REJECTED_BY_GATE2.value, CandidateDisposition.SELECTED_FINAL.value],
        )

        # G3 & G4 must preserve losing parallel sibling as DISCARDED_BY_SELECTOR
        for multi_arm in (Arm.G3_MULTI_NO_CLOUD, Arm.G4_MULTI_WITH_CLOUD):
            mcands = self.db.list_candidates_for_run(by_arm[multi_arm.value].run_id)
            disps = {c.disposition for c in mcands}
            self.assertIn(CandidateDisposition.SELECTED_FINAL.value, disps)
            self.assertIn(CandidateDisposition.DISCARDED_BY_SELECTOR.value, disps)

    def test_consecutive_identical_error_early_stop_and_oom_resource_aborted(self) -> None:
        # 1. Consecutive identical Gate 1 error stops early with EXHAUSTED
        sm_err = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"src/Solver.cs": "STILL_BROKEN\n"},
                    prompt_tokens=100,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.5,
                )
            ),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_err",
            snapshots_dir=self.snaps,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="b" * 64,
            state_machine=sm_err,
        )
        sched.enqueue_matrix(["CAL-01"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="err")
        res_err = sched.run_all_queued()[0]
        self.assertEqual(res_err.agent_verdict, AgentVerdict.EXHAUSTED.value)
        # Early stopped after 2 identical errors (retry_count == 1 < max_retries 4)
        self.assertEqual(res_err.retry_count, 1)

        # 2. OOMKill (exit 137) records RESOURCE_ABORTED (operational, not CLAIMED_REFUTED)
        sm_oom = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    prompt_tokens=100,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.5,
                )
            ),
            gate1_runner=Gate1Runner(
                LocalSubprocessBackend(simulated_oom_command_substring="grep"),
                PROTECTED_FILE,
            ),
            workdirs_root=self.base / "workdirs_oom",
            snapshots_dir=self.snaps,
        )
        sched_oom = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="c" * 64,
            state_machine=sm_oom,
        )
        sched_oom.enqueue_matrix(["CAL-01"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="oom")
        res_oom = sched_oom.run_all_queued()[0]
        self.assertEqual(res_oom.agent_verdict, AgentVerdict.RESOURCE_ABORTED.value)

    def test_at13_real_sigkill_during_gate1_verifying_and_reconcile_resume(self) -> None:
        """AT-13: kill -9 child orchestrator during GATE1_VERIFYING, restart, verify clean recovery."""
        # Create a slow Gate 1 profile that signals readiness and waits to be SIGKILLed
        marker = self.base / "entered_gate1.marker"
        slow_profile = self.base / "slow_ci.yaml"
        slow_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CAL-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {
                            "name": "Wait for SIGKILL",
                            "command": f"touch {marker} && sleep 30",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-KILL",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="S",
                difficulty_weight=1,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(slow_profile),
                hidden_eval_dir=str(self.base / "hidden_assets" / "CAL-KILL"),
            )
        )
        shutil.copy2(self.snaps / "CAL-01.tar", self.snaps / "CAL-KILL.tar")

        # Enqueue run
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="d" * 64,
            state_machine=None,  # type: ignore[arg-type]
        )
        run_ids = sched.enqueue_matrix(
            ["CAL-KILL"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="kill"
        )
        run_id = run_ids[0]

        # Spawn real child process that runs the state machine and gets SIGKILLed mid-Gate 1
        child_script = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from pathlib import Path
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.llm_client import GenerationResponse, MockLLMClient
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup

db = SwarmDB(Path({str(self.db.db_path)!r}))
sync = LedgerSyncBackup(Path({str(self.sync.ledger_repo_dir)!r}), db)
freeze = load_experiment_freeze(Path({str(REPO_ROOT / 'config' / 'experiment_freeze.yaml')!r}))
sm = RunStateMachine(
    db=db,
    sync_backup=sync,
    freeze_cfg=freeze,
    llm_client=MockLLMClient(lambda req: GenerationResponse(file_edits={{"src/Solver.cs": "FIXED\\n"}}, prompt_tokens=10, completion_tokens=5, gpu_occupancy_sec=0.1)),
    gate1_runner=Gate1Runner(LocalSubprocessBackend(), Path({str(PROTECTED_FILE)!r})),
    workdirs_root=Path({str(self.base / 'workdirs_kill')!r}),
    snapshots_dir=Path({str(self.snaps)!r}),
)
sm.execute_run({run_id!r})
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", child_script],
            start_new_session=True,
        )
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "Child never reached GATE1_VERIFYING")
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE1_VERIFYING.value)

        # Send SIGKILL (kill -9) to child process group!
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

        # Confirm DB still reflects interrupted GATE1_VERIFYING state cleanly (no corruption)
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE1_VERIFYING.value)

        # Switch profile back to normal fast check and run startup reconcile + resume
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-KILL",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="S",
                difficulty_weight=1,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / "CAL-KILL"),
            )
        )
        rec = reconcile_on_startup(self.db, self.sync)
        self.assertEqual(len(rec.recovered_runs), 1)
        self.assertEqual(rec.recovered_runs[0]["previous_state"], "GATE1_VERIFYING")
        self.assertEqual(self.db.get_run(run_id).state, RunState.QUEUED.value)

        sm_resume = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    prompt_tokens=50,
                    completion_tokens=10,
                    gpu_occupancy_sec=0.2,
                )
            ),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_kill_resume",
            snapshots_dir=self.snaps,
        )
        resumed = sm_resume.execute_run(run_id)
        self.assertEqual(resumed.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(resumed.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        # Exactly 1 candidate committed (no duplicate)
        self.assertEqual(len(self.db.list_candidates_for_run(run_id)), 1)


if __name__ == "__main__":
    unittest.main()
