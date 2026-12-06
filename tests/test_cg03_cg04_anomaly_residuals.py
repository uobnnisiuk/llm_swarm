"""Anomaly residual regression tests for CG-03 (patch byte binding & audit) and CG-04 (fail-closed request ID)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    GitHubCLITransport,
    InMemoryMockTransport,
    PublishedBranchInfo,
    RemoteComment,
)
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Result, Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import GenerationResponse, MockLLMClient
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    ExternalOpStatus,
    Gate2Decision,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
FREEZE_FILE = REPO_ROOT / "config" / "experiment_freeze.yaml"


def _make_base_snapshot(
    base_dir: Path,
    task_id: str,
    *,
    ci_command: str = "grep -q FIXED src/Solver.cs",
    gitignore_content: str | None = None,
) -> tuple[Path, Path, Path]:
    src_repo = base_dir / f"src_repo_{task_id}"
    src_repo.mkdir(parents=True, exist_ok=True)
    if gitignore_content is not None:
        (src_repo / ".gitignore").write_text(gitignore_content, encoding="utf-8")
    (src_repo / "src").mkdir(exist_ok=True)
    (src_repo / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (src_repo / "tests").mkdir(exist_ok=True)
    (src_repo / "tests" / "BasicTests.cs").write_text("ok\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(src_repo), "init", "-b", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(src_repo), "config", "user.name", "t"], check=True)
    subprocess.run(
        ["git", "-C", str(src_repo), "config", "user.email", "t@localhost"], check=True
    )
    subprocess.run(["git", "-C", str(src_repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(src_repo), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )

    snaps = base_dir / "snapshots"
    build_stripped_tarball(src_repo, "HEAD", snaps / f"{task_id}.tar")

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
                    {"name": "Mock build & test", "command": ci_command},
                ],
            }
        ),
        encoding="utf-8",
    )
    return snaps, spec_path, profile_path


def _make_review_yaml(
    *,
    candidate_id: str,
    patch_sha: str,
    review_request_id: str,
    reviewer_model_id: str = "claude-reviewer",
    decision: str = "APPROVE",
    confidence: str = "high",
) -> str:
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "target_candidate_id": candidate_id,
        "target_patch_sha256": patch_sha,
        "reviewer_model_id": reviewer_model_id,
        "review_request_id": review_request_id,
        "decision": decision,
        "confidence": confidence,
        "findings": [],
        "unresolved_questions": [],
    }
    dumped = yaml.safe_dump(payload, sort_keys=False)
    return f"Review summary:\n\n```yaml\n{dumped}```\n"


class _FakeGHCLI:
    """Stub for GitHubCLITransport._gh returning gh-compatible JSON."""

    def __init__(
        self,
        orch_login: str,
        on_list_comments: Callable[[_FakeGHCLI, str], None] | None = None,
    ) -> None:
        self.orch_login = orch_login
        self.on_list_comments = on_list_comments
        self.prs: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self._pr_seq = 0
        self._comment_seq = 0
        self.posted_bodies: list[str] = []
        self._skip_next_view_hook = False
        self.in_gate2_polling = False

    def add_comment(self, pr_id: str, login: str, body: str) -> str:
        self._comment_seq += 1
        cid = f"IC_{self._comment_seq}"
        self.comments.setdefault(pr_id, []).append(
            {
                "id": cid,
                "author": {"login": login},
                "body": body,
                "createdAt": utc_now_iso(),
            }
        )
        return cid

    def __call__(self, *args: str) -> str:
        if args[:2] == ("pr", "list"):
            return json.dumps(
                [{"number": int(num), "body": pr["body"]} for num, pr in self.prs.items()]
            )
        if args[:2] == ("pr", "create"):
            body = args[args.index("--body") + 1] if "--body" in args else ""
            title = args[args.index("--title") + 1] if "--title" in args else ""
            self._pr_seq += 1
            pr_num = str(self._pr_seq)
            self.prs[pr_num] = {"title": title, "body": body}
            self.comments.setdefault(pr_num, [])
            return f"https://github.com/example-org/isolated-review/pull/{pr_num}\n"
        if args[:2] == ("pr", "comment"):
            pr_id = str(args[2])
            body = args[args.index("--body") + 1]
            self.add_comment(pr_id, self.orch_login, body)
            self.posted_bodies.append(body)
            self._skip_next_view_hook = True
            return (
                f"https://github.com/example-org/isolated-review/pull/{pr_id}"
                f"#issuecomment-{self._comment_seq}\n"
            )
        if args[:2] == ("pr", "view"):
            pr_id = str(args[2])
            if self._skip_next_view_hook:
                self._skip_next_view_hook = False
            elif self.has_review_request():
                self.in_gate2_polling = True
                if self.on_list_comments is not None:
                    self.on_list_comments(self, pr_id)
            return json.dumps({"comments": list(self.comments.get(pr_id, []))})
        raise AssertionError(f"Unexpected _gh invocation: {args!r}")

    def has_review_request(self) -> bool:
        return self.review_request_count() > 0

    def review_request_count(self) -> int:
        return sum(1 for body in self.posted_bodies if "Cloud Review Request" in body)


class _ReceivePathGitHubCLITransport(GitHubCLITransport):
    """GitHubCLITransport with deterministic fake publish_candidate_branch."""

    def publish_candidate_branch(
        self,
        *,
        run_id: str,
        task_id: str,
        candidate: CandidateRecord,
        head_branch: str,
        base_branch: str,
        snapshot_tar: Path | None = None,
        patch_text: str | None = None,
        is_update: bool = False,
    ) -> PublishedBranchInfo:
        patch_sha = candidate.patch_sha256.lower()
        base_sha = hashlib.sha256(
            f"fake-base:{run_id}:{task_id}:{base_branch}".encode("utf-8")
        ).hexdigest()[:40]
        head_sha = hashlib.sha256(
            f"fake-head:{run_id}:{candidate.candidate_id}:{head_branch}:{patch_sha}".encode(
                "utf-8"
            )
        ).hexdigest()[:40]
        return PublishedBranchInfo(
            head_branch=head_branch,
            base_branch=base_branch,
            base_commit_sha=base_sha,
            head_commit_sha=head_sha,
            pr_diff_sha256=patch_sha,
            sent_patch_sha256=patch_sha,
            is_update=is_update,
        )


class TestCG03AnomalyResiduals(unittest.TestCase):
    """CG-03 anomaly residual tests: byte-level patch binding and DB audit persistence."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_cfg = load_experiment_freeze(FREEZE_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _register_task_and_run(
        self,
        *,
        task_id: str,
        run_id: str,
        ci_command: str,
        gitignore_content: str | None = None,
    ) -> Path:
        snaps, spec_path, profile_path = _make_base_snapshot(
            self.base,
            task_id,
            ci_command=ci_command,
            gitignore_content=gitignore_content,
        )
        self.db.upsert_task(
            TaskRecord(
                task_id=task_id,
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(spec_path),
                gate1_profile_path=str(profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / task_id),
            )
        )
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="a" * 64,
                task_id=task_id,
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        return snaps

    def test_cg03_fault_injection_transient_mutation_during_gate1_fails(self) -> None:
        """Fault injection: mutating Solver.cs to TRANSIENT during Gate1Runner.run and restoring it must NOT pass Gate 1."""
        run_id = "run-cg03-transient"
        snaps = self._register_task_and_run(
            task_id="CAL-CG03-TRANSIENT",
            run_id=run_id,
            ci_command="grep -q TRANSIENT src/Solver.cs",
        )
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha=cand.patch_sha256,
                    review_request_id=compute_idem_key(
                        run_id,
                        "POST_REVIEW_REQUEST",
                        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                    ),
                    decision="APPROVE",
                ),
            )

        fake_gh = _FakeGHCLI("orch-bot", on_list_comments=_on_list_comments)
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)
        orig_run = runner.run

        def _mutating_run(workdir: Path, profile_path: Path, *args: Any, **kwargs: Any) -> Gate1Result:
            solver_path = Path(workdir) / "src" / "Solver.cs"
            orig_bytes = solver_path.read_bytes()
            solver_path.write_bytes(b"TRANSIENT\n")
            try:
                return orig_run(workdir, profile_path, *args, **kwargs)
            finally:
                solver_path.write_bytes(orig_bytes)

        sm = RunStateMachine(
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
            gate1_runner=runner,
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        with (
            patch.object(runner, "run", side_effect=_mutating_run),
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", return_value=None),
        ):
            res = sm.execute_run(run_id)

        self.assertNotEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.EXHAUSTED.value)
        self.assertEqual(fake_gh.review_request_count(), 0)
        cands = self.db.list_candidates_for_run(run_id)
        self.assertGreaterEqual(len(cands), 1)
        for cand in cands:
            self.assertEqual(cand.gate1_passed, 0)
            self.assertEqual(cand.disposition, CandidateDisposition.REJECTED_BY_GATE1.value)
            saved_patch = (self.sync.ledger_repo_dir / cand.patch_path).read_text(encoding="utf-8")
            self.assertIn("+FIXED", saved_patch)
            self.assertNotIn("+TRANSIENT", saved_patch)

    def test_cg03_patch_sha_mismatch_from_gate1_fails_closed(self) -> None:
        """state_machine must fail closed with PATCH_SHA_MISMATCH if Gate1Result.patch_sha256 is None or mismatched."""
        run_id = "run-cg03-sha-mismatch"
        snaps = self._register_task_and_run(
            task_id="CAL-CG03-SHAMISMATCH",
            run_id=run_id,
            ci_command="grep -q FIXED src/Solver.cs",
        )
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        fake_gh = _FakeGHCLI("orch-bot")
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)
        orig_run = runner.run

        def _missing_sha_run(workdir: Path, profile_path: Path, *args: Any, **kwargs: Any) -> Gate1Result:
            res = orig_run(workdir, profile_path, *args, **kwargs)
            res.patch_sha256 = None
            return res

        sm = RunStateMachine(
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
            gate1_runner=runner,
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        with (
            patch.object(runner, "run", side_effect=_missing_sha_run),
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", return_value=None),
        ):
            res = sm.execute_run(run_id)

        self.assertNotEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.EXHAUSTED.value)
        cands = self.db.list_candidates_for_run(run_id)
        self.assertGreaterEqual(len(cands), 1)
        self.assertEqual(cands[0].gate1_passed, 0)
        self.assertIn("[GATE1_FAIL:PATCH_SHA_MISMATCH]", cands[0].rejection_reason or "")

    def test_cg03_positive_patch_sha_binding_and_non_reproduced_paths_saved_in_db(self) -> None:
        """Normal path: Gate1Result.patch_sha256 matches saved patch SHA-256 and non_reproduced_paths is persisted in DB."""
        run_id = "run-cg03-audit"
        snaps = self._register_task_and_run(
            task_id="CAL-CG03-AUDIT",
            run_id=run_id,
            ci_command="grep -q FIXED src/Solver.cs",
            gitignore_content="src/ignored.cs\n",
        )
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if state["injected"]:
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha=cand.patch_sha256,
                    review_request_id=compute_idem_key(
                        run_id,
                        "POST_REVIEW_REQUEST",
                        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                    ),
                    decision="APPROVE",
                ),
            )
            state["injected"] = True

        fake_gh = _FakeGHCLI("orch-bot", on_list_comments=_on_list_comments)
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)
        orig_run = runner.run
        captured_g1_results: list[Gate1Result] = []

        def _spy_run(workdir: Path, profile_path: Path, *args: Any, **kwargs: Any) -> Gate1Result:
            g1_res = orig_run(workdir, profile_path, *args, **kwargs)
            captured_g1_results.append(g1_res)
            return g1_res

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={
                        "src/Solver.cs": "FIXED\n",
                        "src/ignored.cs": "SCRATCH_ONLY\n",
                    },
                    prompt_tokens=100,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.5,
                )
            ),
            gate1_runner=runner,
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        with (
            patch.object(runner, "run", side_effect=_spy_run),
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", return_value=None),
        ):
            res = sm.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured_g1_results), 1)
        g1_res = captured_g1_results[0]
        self.assertTrue(g1_res.passed)

        cand = self.db.list_candidates_for_run(run_id)[-1]
        saved_patch = (self.sync.ledger_repo_dir / cand.patch_path).read_text(encoding="utf-8")
        saved_sha = hashlib.sha256(saved_patch.encode("utf-8")).hexdigest()
        self.assertEqual(cand.patch_sha256, saved_sha)
        self.assertEqual(g1_res.patch_sha256, saved_sha)
        self.assertIsNotNone(cand.gate1_non_reproduced_paths)
        self.assertEqual(
            json.loads(cand.gate1_non_reproduced_paths or "[]"),
            ["src/ignored.cs"],
        )

    def test_cg03_write_scope_violation_records_null_non_reproduced_paths(self) -> None:
        """Candidates that skip Gate 1 due to write_scope violation store NULL in gate1_non_reproduced_paths."""
        run_id = "run-cg03-writescope"
        snaps = self._register_task_and_run(
            task_id="CAL-CG03-WS",
            run_id=run_id,
            ci_command="grep -q FIXED src/Solver.cs",
        )
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"../outside.cs": "BAD\n"},
                    prompt_tokens=50,
                    completion_tokens=10,
                    gpu_occupancy_sec=0.1,
                )
            ),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=snaps,
            cloud_client=None,
            hooks=None,
        )
        res = sm.execute_run(run_id)
        self.assertEqual(res.agent_verdict, AgentVerdict.EXHAUSTED.value)
        cands = self.db.list_candidates_for_run(run_id)
        self.assertGreaterEqual(len(cands), 1)
        self.assertEqual(cands[0].gate1_passed, 0)
        self.assertIn("[GATE1_FAIL:WRITE_SCOPE_VIOLATION]", cands[0].rejection_reason or "")
        self.assertIsNone(cands[0].gate1_non_reproduced_paths)


class TestCG04AnomalyResiduals(unittest.TestCase):
    """CG-04 anomaly residual tests: fail-closed when expected review_request_id cannot be determined."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_cfg = load_experiment_freeze(FREEZE_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _setup_unit_candidate(
        self, run_id: str = "run-cg04-unit"
    ) -> tuple[CloudReviewClient, CandidateRecord, str]:
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path="specs/CAL-01.md",
                gate1_profile_path="config/gate1_profiles/CAL-01.yaml",
                hidden_eval_dir="hidden_assets/calibration/CAL-01",
            )
        )
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="f" * 64,
                task_id="CAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.GATE2_REVIEWING.value,
                started_at=utc_now_iso(),
            )
        )
        patch_text = "diff --git a/src/Solver.cs b/src/Solver.cs\n+FIXED\n"
        patch_sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
        cand = CandidateRecord(
            candidate_id=f"cand-{run_id}-i1-s1",
            run_id=run_id,
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            patch_path=f"patches/cand-{run_id}-i1-s1.patch",
            patch_sha256=patch_sha,
            gate1_passed=1,
            gate1_duration_sec=1.0,
            gate1_peak_rss_mib=64.0,
            gate2_decision=Gate2Decision.PENDING.value,
            disposition=CandidateDisposition.PENDING_GATE2.value,
            rejection_reason=None,
            created_at=utc_now_iso(),
        )
        self.db.insert_candidate(cand)
        client = CloudReviewClient(
            self.db,
            InMemoryMockTransport(),
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        return client, cand, patch_text

    def test_cg04_fault_injection_undetermined_request_id_in_full_path_fails_closed(self) -> None:
        """Fault injection: forcing latest_review_request_id -> None in full path must NOT reach CLAIMED_VERIFIED."""
        run_id = "run-cg04-fi-none"
        snaps, spec_path, profile_path = _make_base_snapshot(
            self.base, "CAL-CG04-FI", ci_command="grep -q FIXED src/Solver.cs"
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-CG04-FI",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(spec_path),
                gate1_profile_path=str(profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / "CAL-CG04-FI"),
            )
        )
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="a" * 64,
                task_id="CAL-CG04-FI",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"injected_for_requests": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            req_count = gh.review_request_count()
            if req_count <= state["injected_for_requests"]:
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            # Matching candidate_id and patch_sha256, arbitrary 24-hex review_request_id
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha=cand.patch_sha256,
                    review_request_id="e" * 24,
                    decision="APPROVE",
                ),
            )
            state["injected_for_requests"] = req_count

        fake_gh = _FakeGHCLI("orch-bot", on_list_comments=_on_list_comments)
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        sm = RunStateMachine(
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
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        with (
            patch.object(cloud_client, "latest_review_request_id", return_value=None),
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            res = sm.execute_run(run_id)

        self.assertNotEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cand = self.db.list_candidates_for_run(run_id)[-1]
        self.assertEqual(cand.gate2_decision, Gate2Decision.STALE_HASH.value)
        self.assertIn("(undetermined)", cand.rejection_reason or "")
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertGreaterEqual(len(reviews), 1)
        self.assertTrue(all(r.is_hash_valid == 0 for r in reviews))

    def test_cg04_case_a_missing_request_op_fails_closed(self) -> None:
        """(a) Missing: no request op in external_ops -> latest_review_request_id is None and APPROVE is STALE_HASH."""
        client, cand, _ = self._setup_unit_candidate("run-cg04-case-a")
        expected = client.latest_review_request_id(
            cand.run_id, cand.candidate_id, cand.patch_sha256
        )
        self.assertIsNone(expected)

        comment = RemoteComment(
            comment_id="rev-case-a",
            author="claude-reviewer-bot",
            body=_make_review_yaml(
                candidate_id=cand.candidate_id,
                patch_sha=cand.patch_sha256,
                review_request_id="1" * 24,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id=cand.run_id,
            candidate=cand,
            comment=comment,
            expected_review_request_id=expected,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.STALE_HASH)
        self.assertFalse(outcome.is_hash_valid)
        self.assertTrue(outcome.requires_rereview)
        self.assertIn("(undetermined)", outcome.feedback_summary)
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertTrue((self.sync.ledger_repo_dir / reviews[0].raw_review_path).is_file())

    def test_cg04_case_b_pending_request_op_only_fails_closed(self) -> None:
        """(b) Uncommitted: only a PENDING request op exists -> latest_review_request_id is None and APPROVE is rejected."""
        client, cand, _ = self._setup_unit_candidate("run-cg04-case-b")
        target_ref = f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1"
        pending_idem_key = compute_idem_key(
            cand.run_id, "POST_REVIEW_REQUEST", target_ref
        )
        self.db.create_external_op_if_absent(
            pending_idem_key, cand.run_id, "POST_REVIEW_REQUEST", target_ref
        )

        expected = client.latest_review_request_id(
            cand.run_id, cand.candidate_id, cand.patch_sha256
        )
        self.assertIsNone(expected)

        comment = RemoteComment(
            comment_id="rev-case-b",
            author="claude-reviewer-bot",
            body=_make_review_yaml(
                candidate_id=cand.candidate_id,
                patch_sha=cand.patch_sha256,
                review_request_id=pending_idem_key,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id=cand.run_id,
            candidate=cand,
            comment=comment,
            expected_review_request_id=expected,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.STALE_HASH)
        self.assertFalse(outcome.is_hash_valid)
        self.assertTrue(outcome.requires_rereview)
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)

    def test_cg04_case_c_committed_request_for_other_patch_only_fails_closed(self) -> None:
        """(c) Stale request: only a COMMITTED request op for a different patch SHA exists -> None & STALE_HASH."""
        client, cand, _ = self._setup_unit_candidate("run-cg04-case-c")
        other_patch_sha = hashlib.sha256(b"different patch content").hexdigest()
        self.assertNotEqual(other_patch_sha[:12], cand.patch_sha256[:12])
        old_target_ref = f"{cand.candidate_id}:{other_patch_sha[:12]}:iter-1"
        old_idem_key = compute_idem_key(
            cand.run_id, "POST_REVIEW_REQUEST", old_target_ref
        )
        self.db.create_external_op_if_absent(
            old_idem_key, cand.run_id, "POST_REVIEW_REQUEST", old_target_ref
        )
        self.db.mark_external_op_status(
            old_idem_key, ExternalOpStatus.COMMITTED.value, remote_id="rc-old"
        )

        expected = client.latest_review_request_id(
            cand.run_id, cand.candidate_id, cand.patch_sha256
        )
        self.assertIsNone(expected)

        comment = RemoteComment(
            comment_id="rev-case-c",
            author="claude-reviewer-bot",
            body=_make_review_yaml(
                candidate_id=cand.candidate_id,
                patch_sha=cand.patch_sha256,
                review_request_id=old_idem_key,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id=cand.run_id,
            candidate=cand,
            comment=comment,
            expected_review_request_id=expected,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.STALE_HASH)
        self.assertFalse(outcome.is_hash_valid)
        self.assertTrue(outcome.requires_rereview)
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)

    def test_cg04_case_d_committed_request_for_matching_patch_approves(self) -> None:
        """(d) Valid committed key: COMMITTED request for this candidate + patch -> APPROVED."""
        client, cand, patch_text = self._setup_unit_candidate("run-cg04-case-d")
        pr_id = client.ensure_review_pr(
            run_id=cand.run_id,
            task_id="CAL-01",
            candidate=cand,
            spec_summary="Fix Solver.cs",
            head_branch=f"swarm/{cand.run_id}",
            base_branch=f"swarm/base/{cand.run_id}",
            patch_text=patch_text,
        )
        client.post_review_request(
            run_id=cand.run_id,
            pr_id=pr_id,
            candidate=cand,
            patch_text=patch_text,
            reason="iter-1",
        )
        expected = client.latest_review_request_id(
            cand.run_id, cand.candidate_id, cand.patch_sha256
        )
        expected_key = compute_idem_key(
            cand.run_id,
            "POST_REVIEW_REQUEST",
            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
        )
        self.assertEqual(expected, expected_key)

        comment = RemoteComment(
            comment_id="rev-case-d",
            author="claude-reviewer-bot",
            body=_make_review_yaml(
                candidate_id=cand.candidate_id,
                patch_sha=cand.patch_sha256,
                review_request_id=expected_key,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id=cand.run_id,
            candidate=cand,
            comment=comment,
            expected_review_request_id=expected,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.APPROVED)
        self.assertTrue(outcome.is_hash_valid)
        self.assertFalse(outcome.requires_rereview)
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 1)
        updated_cand = self.db.get_candidate(cand.candidate_id)
        self.assertIsNotNone(updated_cand)
        self.assertEqual(updated_cand.gate2_decision, Gate2Decision.APPROVED.value)


if __name__ == "__main__":
    unittest.main()
