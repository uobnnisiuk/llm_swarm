"""CG-01 tests: P1 source context & leak guard, P2 refinement carry-over, P3 real PR path."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    GitHubCLITransport,
    InMemoryMockTransport,
    RemoteComment,
    parse_branch_lineage_remote_id,
)
from orchestrator.config import ProductionInterferenceError, load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import (
    GenerationRequest,
    GenerationResponse,
    MockLLMClient,
    StrataHTTPClient,
)
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler
from orchestrator.state_machine import RunExecutionHooks, RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _make_rich_snapshot(
    base_dir: Path,
    task_id: str,
    *,
    extra_src_files: dict[str, str] | None = None,
) -> tuple[Path, Path, Path, Path]:
    src_repo = base_dir / f"src_repo_{task_id}"
    src_repo.mkdir(parents=True, exist_ok=True)
    (src_repo / "src").mkdir(exist_ok=True)
    (src_repo / "src" / "Solver.cs").write_text(
        "namespace FootprintSim;\npublic class Solver { public string Run() => \"BUGGY\"; }\n",
        encoding="utf-8",
    )
    (src_repo / "src" / "Helper.cs").write_text(
        "namespace FootprintSim;\npublic static class Helper { public static int Scale() => 2; }\n",
        encoding="utf-8",
    )
    # Protected and hidden files inside and outside src/ that MUST NEVER leak into prompts
    (src_repo / "src" / "FootprintSim.csproj").write_text(
        "<Project><!-- PROTECTED_CSPROJ_SECRET --></Project>\n",
        encoding="utf-8",
    )
    (src_repo / "src" / "Directory.Build.props").write_text(
        "<Project><!-- PROTECTED_PROPS_SECRET --></Project>\n",
        encoding="utf-8",
    )
    (src_repo / "src" / ".hidden").mkdir(exist_ok=True)
    (src_repo / "src" / ".hidden" / "leak.cs").write_text(
        "// HIDDEN_DOT_DIR_SECRET\n",
        encoding="utf-8",
    )
    (src_repo / "src" / "hidden_assets").mkdir(exist_ok=True)
    (src_repo / "src" / "hidden_assets" / "eval.cs").write_text(
        "// HIDDEN_ASSETS_IN_SRC_SECRET\n",
        encoding="utf-8",
    )
    (src_repo / "tests").mkdir(exist_ok=True)
    (src_repo / "tests" / "RegressionTests.cs").write_text(
        "// PROTECTED_TESTS_SECRET_REGRESSION_TEST_NAME\n",
        encoding="utf-8",
    )
    (src_repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (src_repo / ".github" / "workflows" / "ci.yml").write_text(
        "# PROTECTED_WORKFLOW_SECRET\n",
        encoding="utf-8",
    )
    (src_repo / "AGENTS.md").write_text(
        "PROTECTED_AGENTS_MD_SECRET\n",
        encoding="utf-8",
    )

    for rel, content in (extra_src_files or {}).items():
        p = src_repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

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

    hidden_eval_dir = base_dir / "hidden_assets" / task_id
    hidden_eval_dir.mkdir(parents=True, exist_ok=True)
    (hidden_eval_dir / "hidden_eval_test.cs").write_text(
        "// EXTERNAL_HIDDEN_EVAL_SECRET_ORIGINAL_PR_999\n",
        encoding="utf-8",
    )

    spec_path = base_dir / f"{task_id}_spec.md"
    spec_path.write_text(
        "Fix Solver.cs so that Solver.Run() returns FIXED.\n",
        encoding="utf-8",
    )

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
    return snaps, spec_path, profile_path, hidden_eval_dir


class TestCG01RealGenAndPRPath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _register_task(
        self,
        task_id: str,
        *,
        extra_src_files: dict[str, str] | None = None,
    ) -> tuple[Path, Path, Path, Path]:
        snaps, spec_path, profile_path, hidden_eval_dir = _make_rich_snapshot(
            self.base, task_id, extra_src_files=extra_src_files
        )
        self.db.upsert_task(
            TaskRecord(
                task_id=task_id,
                split="calibration",
                snapshot_sha="deadbeef" * 5,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(spec_path),
                gate1_profile_path=str(profile_path),
                hidden_eval_dir=str(hidden_eval_dir),
            )
        )
        return snaps, spec_path, profile_path, hidden_eval_dir

    def test_p1_generation_request_includes_allowed_sources_and_blocks_leaks(self) -> None:
        snaps, _spec, _prof, hidden_eval_dir = self._register_task("CAL-P1")
        captured: list[GenerationRequest] = []

        def _handler(req: GenerationRequest) -> GenerationResponse:
            captured.append(req)
            return GenerationResponse(
                file_edits={
                    "src/Solver.cs": 'namespace FootprintSim;\npublic class Solver { public string Run() => "FIXED"; }\n'
                },
                prompt_tokens=200,
                completion_tokens=50,
                gpu_occupancy_sec=0.4,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p1",
            snapshots_dir=snaps,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="1" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-P1"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="p1")
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0].agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured), 1)

        req = captured[0]
        # Allowed src/ files are present with exact contents
        self.assertIn("src/Solver.cs", req.source_files)
        self.assertIn("src/Helper.cs", req.source_files)
        self.assertIn("BUGGY", req.source_files["src/Solver.cs"])
        self.assertIn("Scale()", req.source_files["src/Helper.cs"])
        self.assertFalse(req.context_metadata.get("truncated"))

        # Protected and hidden paths MUST NOT be present
        for forbidden_path in (
            "src/FootprintSim.csproj",
            "src/Directory.Build.props",
            "src/.hidden/leak.cs",
            "src/hidden_assets/eval.cs",
            "tests/RegressionTests.cs",
            ".github/workflows/ci.yml",
            "AGENTS.md",
        ):
            self.assertNotIn(forbidden_path, req.source_files)

        # Build Strata prompt and verify zero leakage of protected/hidden/calibration metadata
        strata = StrataHTTPClient(endpoint="http://127.0.0.1:8080/v1/chat/completions")
        sys_prompt, user_prompt = strata.build_messages(req)
        combined = f"{sys_prompt}\n{user_prompt}"
        self.assertIn("src/Solver.cs", user_prompt)
        self.assertIn("BUGGY", user_prompt)
        for secret in (
            "PROTECTED_CSPROJ_SECRET",
            "PROTECTED_PROPS_SECRET",
            "HIDDEN_DOT_DIR_SECRET",
            "HIDDEN_ASSETS_IN_SRC_SECRET",
            "PROTECTED_TESTS_SECRET_REGRESSION_TEST_NAME",
            "PROTECTED_WORKFLOW_SECRET",
            "PROTECTED_AGENTS_MD_SECRET",
            "EXTERNAL_HIDDEN_EVAL_SECRET_ORIGINAL_PR_999",
            str(hidden_eval_dir),
            "deadbeef" * 5,
        ):
            self.assertNotIn(secret, combined)

    def test_p1_context_budget_truncation_and_metadata_recording(self) -> None:
        snaps, _spec, _prof, _hidden = self._register_task(
            "CAL-TRUNC",
            extra_src_files={
                "src/LargeA.cs": "// LARGE_A\n" + ("A" * 400) + "\n",
                "src/LargeB.cs": "// LARGE_B\n" + ("B" * 400) + "\n",
            },
        )
        captured: list[GenerationRequest] = []

        def _handler(req: GenerationRequest) -> GenerationResponse:
            captured.append(req)
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=150,
                completion_tokens=40,
                gpu_occupancy_sec=0.3,
            )

        max_chars = 220
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_trunc",
            snapshots_dir=snaps,
            max_context_chars=max_chars,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="2" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-TRUNC"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="trunc")
        completed = sched.run_all_queued()
        self.assertEqual(completed[0].agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured), 1)

        req = captured[0]
        total_chars = sum(len(v) for v in req.source_files.values())
        self.assertLessEqual(total_chars, max_chars)
        # Solver.cs is mentioned in the spec so it must be prioritized first
        self.assertIn("src/Solver.cs", req.source_files)
        self.assertEqual(list(req.source_files.keys())[0], "src/Solver.cs")

        meta = req.context_metadata
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["max_context_chars"], max_chars)
        self.assertEqual(meta["total_source_chars"], total_chars)
        self.assertTrue(len(meta["truncated_files"]) > 0 or len(meta["omitted_files"]) > 0)

        strata = StrataHTTPClient(
            endpoint="http://127.0.0.1:8080/v1/chat/completions",
            max_context_chars=max_chars,
        )
        _sys_p, user_prompt = strata.build_messages(req)
        self.assertIn("Context truncated", user_prompt)

    def test_p2_refinement_loop_passes_previous_candidate_diff_and_state(self) -> None:
        snaps, _spec, _prof, _hidden = self._register_task("CAL-P2")
        captured_g1: list[GenerationRequest] = []

        def _g1_retry_handler(req: GenerationRequest) -> GenerationResponse:
            captured_g1.append(req)
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "ATTEMPT_V1_NOT_YET\n"},
                    prompt_tokens=100,
                    completion_tokens=30,
                    gpu_occupancy_sec=0.2,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED_ON_ITER_2\n"},
                prompt_tokens=120,
                completion_tokens=35,
                gpu_occupancy_sec=0.25,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_g1_retry_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p2",
            snapshots_dir=snaps,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-P2"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="p2")
        completed = sched.run_all_queued()
        self.assertEqual(completed[0].agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured_g1), 2)

        req1, req2 = captured_g1
        self.assertIsNone(req1.previous_candidate_id)
        self.assertEqual(req1.previous_patch_text, "")
        self.assertFalse(req1.context_metadata.get("previous_candidate_included"))

        cands = self.db.list_candidates_for_run(completed[0].run_id)
        self.assertEqual(len(cands), 2)
        self.assertEqual(req2.previous_candidate_id, cands[0].candidate_id)
        self.assertIn("+ATTEMPT_V1_NOT_YET", req2.previous_patch_text)
        self.assertEqual(req2.source_files["src/Solver.cs"], "ATTEMPT_V1_NOT_YET\n")
        self.assertTrue(req2.context_metadata.get("previous_candidate_included"))
        self.assertTrue(req2.context_metadata.get("previous_patch_applied_to_workdir"))

        strata = StrataHTTPClient(endpoint="http://127.0.0.1:8080/v1/chat/completions")
        _sys_p, user_prompt2 = strata.build_messages(req2)
        self.assertIn("Previous Candidate Diff", user_prompt2)
        self.assertIn("+ATTEMPT_V1_NOT_YET", user_prompt2)

    def test_p3_github_cli_transport_branch_create_pr_update_head_and_lineage(self) -> None:
        # Production repo guard must remain strictly enforced
        with self.assertRaises(ProductionInterferenceError):
            GitHubCLITransport("uobnnisiuk/footprint-sim")
        with self.assertRaises(ProductionInterferenceError):
            GitHubCLITransport(
                "isolated-org/sandbox",
                remote_url="https://github.com/uobnnisiuk/footprint-sim.git",
            )

        snaps, _spec, _prof, _hidden = self._register_task("CAL-P3")

        # Create a real local bare git repo acting as the isolated remote repository
        bare_remote = self.base / "isolated_remote.git"
        subprocess.run(
            ["git", "init", "--bare", str(bare_remote)],
            check=True,
            capture_output=True,
            text=True,
        )

        # Fake `gh` CLI state; real `git` commands run against `bare_remote`
        gh_state: dict[str, Any] = {
            "pr_seq": 0,
            "comment_seq": 0,
            "prs": {},
            "comments": {},
            "pr_create_calls": 0,
            "pr_edit_calls": 0,
        }

        def _parse_flag(args: list[str], flag: str) -> str:
            idx = args.index(flag)
            return args[idx + 1]

        def _fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "git":
                return subprocess.run(cmd, **kwargs)
            self.assertEqual(cmd[0], "gh")
            args = list(cmd[1:])
            if args[:2] == ["pr", "list"]:
                payload = [
                    {"number": int(num), "body": pr["body"]}
                    for num, pr in gh_state["prs"].items()
                ]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            if args[:2] == ["pr", "create"]:
                gh_state["pr_create_calls"] += 1
                head = _parse_flag(args, "--head")
                base = _parse_flag(args, "--base")
                title = _parse_flag(args, "--title")
                body = _parse_flag(args, "--body")
                # Verify both base and head branches were actually pushed to bare_remote!
                for br in (base, head):
                    chk = subprocess.run(
                        ["git", "-C", str(bare_remote), "rev-parse", "--verify", f"refs/heads/{br}"],
                        capture_output=True,
                        text=True,
                    )
                    if chk.returncode != 0:
                        return subprocess.CompletedProcess(
                            cmd, 1, "", f"branch {br} not found on remote"
                        )
                gh_state["pr_seq"] += 1
                num = str(gh_state["pr_seq"])
                gh_state["prs"][num] = {
                    "number": int(num),
                    "title": title,
                    "body": body,
                    "head": head,
                    "base": base,
                }
                gh_state["comments"].setdefault(num, [])
                return subprocess.CompletedProcess(
                    cmd, 0, f"https://github.com/isolated-org/swarm-review/pull/{num}\n", ""
                )
            if args[:2] == ["pr", "edit"]:
                gh_state["pr_edit_calls"] += 1
                num = args[2]
                pr = gh_state["prs"][num]
                if "--title" in args:
                    pr["title"] = _parse_flag(args, "--title")
                if "--body" in args:
                    pr["body"] = _parse_flag(args, "--body")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if args[:2] == ["pr", "comment"]:
                num = args[2]
                body = _parse_flag(args, "--body")
                gh_state["comment_seq"] += 1
                gh_state["comments"].setdefault(num, []).append(
                    {
                        "id": f"gh-c-{gh_state['comment_seq']}",
                        "author": {"login": "swarm-orchestrator"},
                        "body": body,
                        "createdAt": utc_now_iso(),
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if args[:2] == ["pr", "view"]:
                num = args[2]
                json_field = _parse_flag(args, "--json")
                if json_field == "comments":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        json.dumps({"comments": gh_state["comments"].get(num, [])}),
                        "",
                    )
                if json_field == "headRefOid":
                    head = gh_state["prs"][num]["head"]
                    oid = subprocess.run(
                        ["git", "-C", str(bare_remote), "rev-parse", f"refs/heads/{head}"],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout.strip()
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"headRefOid": oid}), ""
                    )
            return subprocess.CompletedProcess(cmd, 1, "", f"Unsupported fake gh cmd: {cmd}")

        transport = GitHubCLITransport(
            "isolated-org/swarm-review",
            remote_url=str(bare_remote),
            command_runner=_fake_runner,
        )
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"gemini-task-agent": "gemini-task-agent"},
        )

        captured_reqs: list[GenerationRequest] = []

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            captured_reqs.append(req)
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED_CANDIDATE_V1\n"},
                    prompt_tokens=300,
                    completion_tokens=60,
                    gpu_occupancy_sec=0.5,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED_CANDIDATE_V2\n"},
                prompt_tokens=320,
                completion_tokens=65,
                gpu_occupancy_sec=0.55,
            )

        reviewed_cands: set[str] = set()

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            if cand.candidate_id in reviewed_cands:
                return []
            reviewed_cands.add(cand.candidate_id)
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            decision = "REQUEST_CHANGES" if cand.iteration_no == 1 else "APPROVE"
            body = (
                "```yaml\n"
                'schema_version: "v1"\n'
                f'review_request_id: "{req_id}"\n'
                f'target_candidate_id: "{cand.candidate_id}"\n'
                f'target_patch_sha256: "{cand.patch_sha256}"\n'
                'reviewer_model_id: "gemini-task-agent"\n'
                f'decision: "{decision}"\n'
                'confidence: "high"\n'
                "findings: []\n"
                "unresolved_questions: []\n"
                "```\n"
            )
            gh_state["comment_seq"] += 1
            gh_state["comments"].setdefault(pr_id, []).append(
                {
                    "id": f"gh-rev-{gh_state['comment_seq']}",
                    "author": {"login": "gemini-task-agent"},
                    "body": body,
                    "createdAt": utc_now_iso(),
                }
            )
            return []

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p3",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="4" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-P3"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="p3")
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 1)
        run = completed[0]
        self.assertEqual(run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(run.retry_count, 1)

        # P2 check on Gate 2 refinement loop
        self.assertEqual(len(captured_reqs), 2)
        self.assertIn("+FIXED_CANDIDATE_V1", captured_reqs[1].previous_patch_text)

        # P3 check: exactly ONE PR created, updated in place on candidate v2 (no second PR!)
        self.assertEqual(gh_state["pr_create_calls"], 1)
        self.assertEqual(gh_state["pr_edit_calls"], 1)
        self.assertEqual(len(gh_state["prs"]), 1)

        cands = self.db.list_candidates_for_run(run.run_id)
        self.assertEqual(len(cands), 2)
        cand_v1, cand_v2 = cands
        self.assertEqual(cand_v1.disposition, CandidateDisposition.REJECTED_BY_GATE2.value)
        self.assertEqual(cand_v2.disposition, CandidateDisposition.SELECTED_FINAL.value)

        # Verify external_ops lineage records
        ext_ops = [
            dict(r)
            for r in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? ORDER BY created_at, idem_key",
                (run.run_id,),
            ).fetchall()
        ]
        create_ops = [o for o in ext_ops if o["logical_op_type"] == "CREATE_PR"]
        sync_ops = [o for o in ext_ops if o["logical_op_type"] == "SYNC_PR_HEAD"]
        req_ops = [o for o in ext_ops if o["logical_op_type"] == "POST_REVIEW_REQUEST"]
        self.assertEqual(len(create_ops), 1)
        self.assertEqual(len(sync_ops), 2)
        self.assertEqual(len(req_ops), 2)

        lineage_v1 = parse_branch_lineage_remote_id(sync_ops[0]["remote_id"])
        lineage_v2 = parse_branch_lineage_remote_id(sync_ops[1]["remote_id"])
        self.assertEqual(lineage_v1["base"], lineage_v2["base"])
        self.assertNotEqual(lineage_v1["head_commit_sha"], lineage_v2["head_commit_sha"])
        self.assertEqual(lineage_v1["pr_diff_sha256"], cand_v1.patch_sha256)
        self.assertEqual(lineage_v1["sent_patch_sha256"], cand_v1.patch_sha256)
        self.assertEqual(lineage_v2["pr_diff_sha256"], cand_v2.patch_sha256)
        self.assertEqual(lineage_v2["sent_patch_sha256"], cand_v2.patch_sha256)

        # Cross-check actual git diff in bare_remote matches candidate v2 patch SHA-256!
        base_ref = f"refs/heads/swarm/base/{run.run_id}"
        head_ref = f"refs/heads/swarm/{run.run_id}"
        remote_base_sha = subprocess.run(
            ["git", "-C", str(bare_remote), "rev-parse", base_ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        remote_head_sha = subprocess.run(
            ["git", "-C", str(bare_remote), "rev-parse", head_ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(remote_base_sha, lineage_v2["base"])
        self.assertEqual(remote_head_sha, lineage_v2["head_commit_sha"])
        self.assertEqual(transport.get_pr_head_sha("1"), remote_head_sha)

        remote_diff = subprocess.run(
            ["git", "-C", str(bare_remote), "diff", remote_base_sha, remote_head_sha],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        remote_diff_sha = hashlib.sha256(remote_diff.encode("utf-8")).hexdigest()
        self.assertEqual(remote_diff_sha, cand_v2.patch_sha256)

        # Verify review request comments bind to exact commit SHA and PR diff SHA
        orchestrator_comments = [
            c["body"]
            for c in gh_state["comments"]["1"]
            if c["author"]["login"] == "swarm-orchestrator"
        ]
        self.assertEqual(len(orchestrator_comments), 2)
        self.assertIn(lineage_v1["head_commit_sha"], orchestrator_comments[0])
        self.assertIn(cand_v1.patch_sha256, orchestrator_comments[0])
        self.assertIn(lineage_v2["head_commit_sha"], orchestrator_comments[1])
        self.assertIn(cand_v2.patch_sha256, orchestrator_comments[1])

    def test_existing_mock_transport_flow_intact(self) -> None:
        snaps, _spec, _prof, _hidden = self._register_task("CAL-MOCK")
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"gemini-task-agent": "gemini-task-agent"},
        )

        def _hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            body = (
                "```yaml\n"
                'schema_version: "v1"\n'
                f'review_request_id: "{req_id}"\n'
                f'target_candidate_id: "{cand.candidate_id}"\n'
                f'target_patch_sha256: "{cand.patch_sha256}"\n'
                'reviewer_model_id: "gemini-task-agent"\n'
                'decision: "APPROVE"\n'
                'confidence: "high"\n'
                "findings: []\n"
                "unresolved_questions: []\n"
                "```\n"
            )
            return [
                RemoteComment(
                    comment_id="mock-ok-1",
                    author="gemini-task-agent",
                    body=body,
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    prompt_tokens=80,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.1,
                )
            ),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_mock",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="5" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-MOCK"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="mock")
        res = sched.run_all_queued()[0]
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(transport.prs), 1)


if __name__ == "__main__":
    unittest.main()
