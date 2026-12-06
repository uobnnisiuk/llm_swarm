"""CG-01 tests: real source context (P1), refinement carry-over (P2), and real PR path (P3)."""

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
    build_generation_messages,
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


def _create_snapshot_fixture(
    base_dir: Path,
    task_id: str,
    *,
    src_files: dict[str, str],
    extra_files: dict[str, str] | None = None,
    spec_text: str = "Fix src/Solver.cs so it contains FIXED.\n",
    gate1_command: str = "grep -q FIXED src/Solver.cs",
) -> tuple[Path, Path, Path]:
    src_repo = base_dir / f"src_repo_{task_id}"
    src_repo.mkdir(parents=True, exist_ok=True)
    for rel_path, content in src_files.items():
        full = src_repo / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    for rel_path, content in (extra_files or {}).items():
        full = src_repo / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")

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
    spec_path.write_text(spec_text, encoding="utf-8")

    profile_path = base_dir / f"{task_id}_ci.yaml"
    profile_path.write_text(
        yaml.safe_dump(
            {
                "task_id": task_id,
                "environment": {},
                "container_options": {"network": "none", "memory_limit_gib": 6.0},
                "steps": [
                    {"name": "Mock build & test", "command": gate1_command},
                ],
            }
        ),
        encoding="utf-8",
    )
    return snaps, spec_path, profile_path


DEFAULT_TEST_REVIEW_REQUEST_ID = "a" * 24


def _make_review_yaml(
    candidate_id: str,
    patch_sha: str,
    decision: str,
    *,
    description: str = "Looks good",
    review_request_id: str = DEFAULT_TEST_REVIEW_REQUEST_ID,
) -> str:
    return (
        "```yaml\n"
        'schema_version: "v1"\n'
        f'target_candidate_id: "{candidate_id}"\n'
        f'target_patch_sha256: "{patch_sha}"\n'
        'reviewer_model_id: "gemini-task-agent"\n'
        f'review_request_id: "{review_request_id}"\n'
        f'decision: "{decision}"\n'
        'confidence: "high"\n'
        "findings:\n"
        '  - severity: "minor"\n'
        '    file: "src/Solver.cs"\n'
        "    line: 1\n"
        '    category: "correctness"\n'
        f'    description: "{description}"\n'
        "unresolved_questions: []\n"
        "token_usage:\n"
        "  prompt_tokens: 400\n"
        "  completion_tokens: 80\n"
        "```\n"
    )


class _FakeGitHubCLI:
    """Stub for `gh` CLI paired with real `git` execution against a local bare repository."""

    def __init__(self, isolated_repo: str, bare_remote: Path) -> None:
        self.isolated_repo = isolated_repo
        self.bare_remote = bare_remote
        self.prs: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.gh_calls: list[list[str]] = []
        self.git_calls: list[list[str]] = []
        self._pr_seq = 41
        self._comment_seq = 0

    def inject_reviewer_comment(self, pr_id: str, author: str, body: str) -> str:
        self._comment_seq += 1
        cid = f"gh-rev-{self._comment_seq}"
        self.comments.setdefault(pr_id, []).append(
            {
                "id": cid,
                "author": {"login": author},
                "body": body,
                "createdAt": utc_now_iso(),
            }
        )
        return cid

    def run(
        self,
        cmd: list[str],
        *,
        capture_output: bool = True,
        text: bool = True,
        check: bool = False,
        input: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            self.git_calls.append(list(cmd))
            return subprocess.run(
                cmd,
                capture_output=capture_output,
                text=text,
                check=check,
                input=input,
                env=env,
            )

        if cmd[0] != "gh":
            raise AssertionError(f"Unexpected executable: {cmd[0]!r}")

        self.gh_calls.append(list(cmd))
        # Verify -R <isolated_repo> is always passed
        if "-R" in cmd:
            repo_idx = cmd.index("-R") + 1
            if cmd[repo_idx] != self.isolated_repo:
                return subprocess.CompletedProcess(
                    cmd, 1, "", f"Unexpected repo {cmd[repo_idx]!r}"
                )

        if cmd[1:3] == ["pr", "list"]:
            payload = [
                {"number": int(pr_id), "body": pr["body"]}
                for pr_id, pr in self.prs.items()
            ]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        if cmd[1:3] == ["pr", "create"]:
            self._pr_seq += 1
            pr_id = str(self._pr_seq)
            title = cmd[cmd.index("--title") + 1]
            body = cmd[cmd.index("--body") + 1]
            head = cmd[cmd.index("--head") + 1]
            base = cmd[cmd.index("--base") + 1]
            labels: list[str] = []
            for idx, tok in enumerate(cmd):
                if tok == "--label" and idx + 1 < len(cmd):
                    labels.append(cmd[idx + 1])
            self.prs[pr_id] = {
                "title": title,
                "body": body,
                "head": head,
                "base": base,
                "labels": labels,
                "edit_count": 0,
            }
            self.comments.setdefault(pr_id, [])
            url = f"https://github.com/{self.isolated_repo}/pull/{pr_id}\n"
            return subprocess.CompletedProcess(cmd, 0, url, "")

        if cmd[1:3] == ["pr", "edit"]:
            pr_id = cmd[3]
            pr = self.prs.get(pr_id)
            if pr is None:
                return subprocess.CompletedProcess(cmd, 1, "", f"PR not found: {pr_id}")
            if "--title" in cmd:
                pr["title"] = cmd[cmd.index("--title") + 1]
            if "--body" in cmd:
                pr["body"] = cmd[cmd.index("--body") + 1]
            pr["edit_count"] += 1
            return subprocess.CompletedProcess(cmd, 0, "", "")

        if cmd[1:3] == ["pr", "comment"]:
            pr_id = cmd[3]
            body = cmd[cmd.index("--body") + 1]
            self._comment_seq += 1
            cid = f"gh-cmt-{self._comment_seq}"
            self.comments.setdefault(pr_id, []).append(
                {
                    "id": cid,
                    "author": {"login": "swarm-orchestrator"},
                    "body": body,
                    "createdAt": utc_now_iso(),
                }
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        if cmd[1:3] == ["pr", "view"]:
            pr_id = cmd[3]
            json_field = cmd[cmd.index("--json") + 1]
            if json_field == "comments":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({"comments": self.comments.get(pr_id, [])}),
                    "",
                )
            if json_field == "headRefOid":
                pr = self.prs[pr_id]
                head_ref = f"refs/heads/{pr['head']}"
                rev = subprocess.run(
                    ["git", "-C", str(self.bare_remote), "rev-parse", head_ref],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"headRefOid": rev}), ""
                )

        return subprocess.CompletedProcess(cmd, 1, "", f"Unsupported gh command: {cmd}")


class TestCG01GenerationAndPRPath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_cfg = load_experiment_freeze(
            REPO_ROOT / "config" / "experiment_freeze.yaml"
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _register_task(
        self, task_id: str, spec_path: Path, profile_path: Path
    ) -> None:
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

    def test_p1_generation_request_includes_allowed_sources_and_blocks_protected_hidden_and_leaks(
        self,
    ) -> None:
        snaps, spec_path, profile_path = _create_snapshot_fixture(
            self.base,
            "CG01-P1",
            src_files={
                "src/Solver.cs": "public class Solver { public string Status => \"BUGGY\"; }\n",
                "src/Helper.cs": "public class Helper { public int Value => 7; }\n",
                "src/FootprintSim.csproj": "<Project>PROTECTED_CSPROJ_SECRET</Project>\n",
                "src/Directory.Build.props": "<Project>PROTECTED_PROPS_SECRET</Project>\n",
                "src/hidden_assets/secret.txt": "HIDDEN_SUBDIR_SECRET\n",
                "src/LeakCandidate.cs": "// SYNTHETIC_FIX_SHA_LEAK_TOKEN\n",
            },
            extra_files={
                "tests/BasicTests.cs": "TEST_SUITE_PROTECTED_SECRET\n",
                ".github/workflows/ci.yml": "CI_WORKFLOW_PROTECTED_SECRET\n",
                "AGENTS.md": "AGENTS_GOVERNANCE_SECRET\n",
                "hidden_assets/eval_case.cs": "TOPLEVEL_HIDDEN_EVAL_SECRET\n",
            },
        )
        self._register_task("CG01-P1", spec_path, profile_path)

        captured_requests: list[GenerationRequest] = []
        forbidden_terms = (
            "SYNTHETIC_FIX_SHA_LEAK_TOKEN",
            "SYNTHETIC_ORIG_PR_9999",
            "SYNTHETIC_REGRESSION_TEST_NAME",
        )

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            captured_requests.append(req)
            return GenerationResponse(
                file_edits={
                    "src/Solver.cs": "public class Solver { public string Status => \"FIXED\"; }\n"
                },
                prompt_tokens=200,
                completion_tokens=40,
                gpu_occupancy_sec=0.3,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p1",
            snapshots_dir=snaps,
            forbidden_terms=forbidden_terms,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="1" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CG01-P1"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="p1")
        done = sched.run_all_queued()
        self.assertEqual(done[0].agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured_requests), 1)

        req = captured_requests[0]
        self.assertIn("src/Solver.cs", req.source_files)
        self.assertIn("src/Helper.cs", req.source_files)
        self.assertIn("BUGGY", req.source_files["src/Solver.cs"])
        self.assertIn("Value => 7", req.source_files["src/Helper.cs"])

        # Protected paths, hidden assets, and leak-tainted files must be absent
        for forbidden_path in (
            "src/FootprintSim.csproj",
            "src/Directory.Build.props",
            "src/hidden_assets/secret.txt",
            "src/LeakCandidate.cs",
            "tests/BasicTests.cs",
            ".github/workflows/ci.yml",
            "AGENTS.md",
            "hidden_assets/eval_case.cs",
        ):
            self.assertNotIn(forbidden_path, req.source_files)

        self.assertGreaterEqual(req.context_metadata["excluded_protected_count"], 2)
        self.assertGreaterEqual(req.context_metadata["excluded_hidden_count"], 1)
        self.assertEqual(req.context_metadata["excluded_leak_count"], 1)

        # Prompt built by StrataHTTPClient must contain allowed sources and zero secrets
        strata = StrataHTTPClient(
            "http://localhost:8080/v1/chat/completions",
            protected_paths_file=PROTECTED_FILE,
            forbidden_terms=forbidden_terms,
        )
        _, user_prompt = strata.build_messages(req)
        self.assertIn("--- FILE: src/Solver.cs ---", user_prompt)
        self.assertIn("BUGGY", user_prompt)
        for secret in (
            "PROTECTED_CSPROJ_SECRET",
            "PROTECTED_PROPS_SECRET",
            "HIDDEN_SUBDIR_SECRET",
            "SYNTHETIC_FIX_SHA_LEAK_TOKEN",
            "TEST_SUITE_PROTECTED_SECRET",
            "CI_WORKFLOW_PROTECTED_SECRET",
            "AGENTS_GOVERNANCE_SECRET",
            "TOPLEVEL_HIDDEN_EVAL_SECRET",
        ):
            self.assertNotIn(secret, user_prompt)

        # Calibration identifier leakage in spec_text must be rejected fail-closed
        leaked_req = GenerationRequest(
            run_id="r-leak",
            task_id="CG01-P1",
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            spec_text="Do not leak SYNTHETIC_ORIG_PR_9999 or SYNTHETIC_REGRESSION_TEST_NAME.",
            forbidden_terms=forbidden_terms,
        )
        with self.assertRaises(ValueError):
            build_generation_messages(leaked_req)

    def test_p1_context_budget_truncation_and_metadata_recording(self) -> None:
        solver_body = "public class Solver { // BUGGY\n" + ("// s\n" * 10) + "}\n"
        medium_body = "public class Medium {\n" + ("// medium line content\n" * 12) + "}\n"
        large_body = "public class Large {\n" + ("// large filler content\n" * 20) + "}\n"

        snaps, spec_path, profile_path = _create_snapshot_fixture(
            self.base,
            "CG01-TRUNC",
            src_files={
                "src/Solver.cs": solver_body,
                "src/Medium.cs": medium_body,
                "src/Large.cs": large_body,
            },
            spec_text="Update src/Solver.cs so it contains FIXED.\n",
        )
        self._register_task("CG01-TRUNC", spec_path, profile_path)

        captured_requests: list[GenerationRequest] = []
        budget = len(solver_body) + 80

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            captured_requests.append(req)
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=150,
                completion_tokens=30,
                gpu_occupancy_sec=0.2,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_trunc",
            snapshots_dir=snaps,
            max_context_chars=budget,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="2" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(
            ["CG01-TRUNC"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="trunc"
        )
        done = sched.run_all_queued()
        self.assertEqual(done[0].agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(captured_requests), 1)

        req = captured_requests[0]
        meta = req.context_metadata
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["max_context_chars"], budget)
        self.assertLessEqual(meta["total_source_chars"], budget)
        # Spec-referenced src/Solver.cs must be prioritized and included intact
        self.assertEqual(req.source_files["src/Solver.cs"], solver_body)
        self.assertTrue(meta["truncated_files"] or meta["omitted_files"])
        self.assertIn("src/Large.cs", meta["truncated_files"] + meta["omitted_files"])

        _, user_prompt = build_generation_messages(req, max_context_chars=budget)
        self.assertIn(f"[Context truncated to {budget} chars;", user_prompt)

    def test_p2_refinement_loop_carries_previous_candidate_diff(self) -> None:
        snaps, spec_path, profile_path = _create_snapshot_fixture(
            self.base,
            "CG01-P2",
            src_files={
                "src/Solver.cs": "INITIAL_BUGGY\n",
                "src/Helper.cs": "HELPER_OK\n",
            },
        )
        self._register_task("CG01-P2", spec_path, profile_path)

        # 1. Gate 1 failure refinement loop (iter 1 fails Gate 1 -> iter 2 receives iter 1 diff)
        g1_requests: list[GenerationRequest] = []

        def _g1_handler(req: GenerationRequest) -> GenerationResponse:
            g1_requests.append(req)
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "ATTEMPT_ONE_STILL_BROKEN\n"},
                    prompt_tokens=100,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.2,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED_ON_ITER_TWO\n"},
                prompt_tokens=120,
                completion_tokens=25,
                gpu_occupancy_sec=0.2,
            )

        sm_g1 = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_g1_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p2_g1",
            snapshots_dir=snaps,
        )
        sched_g1 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm_g1,
        )
        sched_g1.enqueue_matrix(
            ["CG01-P2"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="p2g1"
        )
        res_g1 = sched_g1.run_all_queued()[0]
        self.assertEqual(res_g1.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(g1_requests), 2)

        self.assertIsNone(g1_requests[0].previous_candidate_id)
        self.assertEqual(g1_requests[0].previous_patch_text, "")
        self.assertIsNotNone(g1_requests[1].previous_candidate_id)
        self.assertIn("+ATTEMPT_ONE_STILL_BROKEN", g1_requests[1].previous_patch_text)
        self.assertEqual(
            g1_requests[1].source_files["src/Solver.cs"],
            "ATTEMPT_ONE_STILL_BROKEN\n",
        )
        self.assertTrue(g1_requests[1].context_metadata["previous_candidate_included"])
        self.assertTrue(
            g1_requests[1].context_metadata["previous_patch_applied_to_workdir"]
        )
        _, iter2_prompt = build_generation_messages(g1_requests[1])
        self.assertIn("Previous Candidate Diff", iter2_prompt)
        self.assertIn("+ATTEMPT_ONE_STILL_BROKEN", iter2_prompt)

        # 2. Gate 2 REQUEST_CHANGES refinement loop (iter 2 receives iter 1 diff)
        g2_requests: list[GenerationRequest] = []
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        rev_seq = {"n": 0}

        def _g2_handler(req: GenerationRequest) -> GenerationResponse:
            g2_requests.append(req)
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED_V1_NEEDS_POLISH\n"},
                    prompt_tokens=110,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.2,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED_V2_CLEAN\n"},
                prompt_tokens=130,
                completion_tokens=25,
                gpu_occupancy_sec=0.2,
            )

        def _g2_hook(
            run_id: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            rev_seq["n"] += 1
            decision = "REQUEST_CHANGES" if cand.iteration_no == 1 else "APPROVE"
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id=f"p2-rev-{rev_seq['n']}",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        decision,
                        description="Please polish V1" if decision == "REQUEST_CHANGES" else "Approved",
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm_g2 = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_g2_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_p2_g2",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_g2_hook),
        )
        sched_g2 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm_g2,
        )
        sched_g2.enqueue_matrix(
            ["CG01-P2"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="p2g2"
        )
        res_g2 = sched_g2.run_all_queued()[0]
        self.assertEqual(res_g2.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(g2_requests), 2)
        self.assertIn("+FIXED_V1_NEEDS_POLISH", g2_requests[1].previous_patch_text)
        self.assertEqual(
            g2_requests[1].source_files["src/Solver.cs"],
            "FIXED_V1_NEEDS_POLISH\n",
        )

    def test_p3_github_cli_transport_branch_push_pr_create_update_and_lineage(
        self,
    ) -> None:
        # Production repository write guard (both isolated_repo and remote_url)
        with self.assertRaises(ProductionInterferenceError):
            GitHubCLITransport("uobnnisiuk/footprint-sim")
        with self.assertRaises(ProductionInterferenceError):
            GitHubCLITransport(
                "org/isolated-review-repo",
                remote_url="https://github.com/uobnnisiuk/footprint-sim.git",
            )

        snaps, spec_path, profile_path = _create_snapshot_fixture(
            self.base,
            "CG01-P3",
            src_files={"src/Solver.cs": "BUGGY_BASE\n"},
        )
        self._register_task("CG01-P3", spec_path, profile_path)

        bare_remote = self.base / "isolated_remote.git"
        subprocess.run(
            ["git", "init", "--bare", str(bare_remote)],
            check=True,
            capture_output=True,
        )
        fake_gh = _FakeGitHubCLI("org/isolated-review-repo", bare_remote)
        transport = GitHubCLITransport(
            "org/isolated-review-repo",
            remote_url=str(bare_remote),
            command_runner=fake_gh.run,
        )
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED_ITER_1\n"},
                    prompt_tokens=200,
                    completion_tokens=40,
                    gpu_occupancy_sec=0.3,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED_ITER_2\n"},
                prompt_tokens=220,
                completion_tokens=45,
                gpu_occupancy_sec=0.3,
            )

        def _review_hook(
            run_id: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            decision = "REQUEST_CHANGES" if cand.iteration_no == 1 else "APPROVE"
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            fake_gh.inject_reviewer_comment(
                pr_id,
                "gemini-task-agent",
                _make_review_yaml(
                    cand.candidate_id,
                    cand.patch_sha256,
                    decision,
                    description="Refine iter 1" if decision == "REQUEST_CHANGES" else "LGTM",
                    review_request_id=req_id,
                ),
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
            freeze_sha256="5" * 64,
            state_machine=sm,
        )
        run_ids = sched.enqueue_matrix(
            ["CG01-P3"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="p3"
        )
        run_id = run_ids[0]
        res = sched.run_all_queued()[0]
        self.assertEqual(res.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(res.retry_count, 1)

        # Exactly 1 PR created; updated in-place on iter 2 (never creates a second PR)
        pr_creates = [c for c in fake_gh.gh_calls if c[1:3] == ["pr", "create"]]
        pr_edits = [c for c in fake_gh.gh_calls if c[1:3] == ["pr", "edit"]]
        self.assertEqual(len(pr_creates), 1)
        self.assertEqual(len(pr_edits), 1)
        self.assertEqual(len(fake_gh.prs), 1)

        pr_id = next(iter(fake_gh.prs.keys()))
        pr_obj = fake_gh.prs[pr_id]
        self.assertEqual(pr_obj["head"], f"swarm/{run_id}")
        self.assertEqual(pr_obj["base"], f"swarm/base/{run_id}")
        self.assertEqual(pr_obj["edit_count"], 1)

        # Verify actual pushed branches & diff SHA-256 on the isolated bare repository
        base_ref = f"refs/heads/swarm/base/{run_id}"
        head_ref = f"refs/heads/swarm/{run_id}"
        remote_head_sha = subprocess.run(
            ["git", "-C", str(bare_remote), "rev-parse", head_ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        remote_diff = subprocess.run(
            ["git", "-C", str(bare_remote), "diff", base_ref, head_ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        remote_diff_sha = hashlib.sha256(remote_diff.encode("utf-8")).hexdigest()

        cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(cands), 2)
        cand1, cand2 = cands
        self.assertEqual(cand1.disposition, CandidateDisposition.REJECTED_BY_GATE2.value)
        self.assertEqual(cand2.disposition, CandidateDisposition.SELECTED_FINAL.value)
        self.assertEqual(remote_diff_sha, cand2.patch_sha256.lower())
        self.assertEqual(transport.get_pr_head_sha(pr_id), remote_head_sha)

        # Cross-check lineage recorded in external_ops
        op_rows = [
            dict(r)
            for r in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? ORDER BY created_at, idem_key",
                (run_id,),
            ).fetchall()
        ]
        sync_ops = [op for op in op_rows if op["logical_op_type"] == "SYNC_PR_HEAD"]
        create_ops = [op for op in op_rows if op["logical_op_type"] == "CREATE_PR"]
        req_ops = [op for op in op_rows if op["logical_op_type"] == "POST_REVIEW_REQUEST"]
        self.assertEqual(len(sync_ops), 2)
        self.assertEqual(len(create_ops), 1)
        self.assertEqual(create_ops[0]["remote_id"], pr_id)
        self.assertEqual(len(req_ops), 2)

        parsed_by_cand: dict[str, dict[str, str]] = {}
        for op in sync_ops:
            self.assertEqual(op["status"], "COMMITTED")
            parts = str(op["target_ref"]).split(":", 2)
            parsed_by_cand[parts[1]] = parse_branch_lineage_remote_id(str(op["remote_id"]))

        lin1 = parsed_by_cand[cand1.candidate_id]
        lin2 = parsed_by_cand[cand2.candidate_id]
        self.assertNotEqual(lin1["head_commit_sha"], lin2["head_commit_sha"])
        self.assertEqual(lin1["base"], lin2["base"])
        self.assertEqual(lin1["pr_diff_sha256"], cand1.patch_sha256.lower())
        self.assertEqual(lin1["sent_patch_sha256"], cand1.patch_sha256.lower())
        self.assertEqual(lin2["pr_diff_sha256"], cand2.patch_sha256.lower())
        self.assertEqual(lin2["sent_patch_sha256"], cand2.patch_sha256.lower())
        self.assertEqual(lin2["head_commit_sha"], remote_head_sha)

        # Review request comments must bind candidate_id, patch SHA-256, and target commit SHA
        orchestrator_comments = [
            c["body"]
            for c in fake_gh.comments[pr_id]
            if c["author"]["login"] == "swarm-orchestrator"
        ]
        self.assertEqual(len(orchestrator_comments), 2)
        self.assertIn(cand1.candidate_id, orchestrator_comments[0])
        self.assertIn(lin1["head_commit_sha"], orchestrator_comments[0])
        self.assertIn(cand1.patch_sha256, orchestrator_comments[0])
        self.assertIn(cand2.candidate_id, orchestrator_comments[1])
        self.assertIn(lin2["head_commit_sha"], orchestrator_comments[1])
        self.assertIn(cand2.patch_sha256, orchestrator_comments[1])

    def test_mock_transport_normal_flow_intact(self) -> None:
        snaps, spec_path, profile_path = _create_snapshot_fixture(
            self.base,
            "CG01-MOCK",
            src_files={"src/Solver.cs": "BUGGY\n"},
        )
        self._register_task("CG01-MOCK", spec_path, profile_path)

        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        rev_count = {"n": 0}

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            return GenerationResponse(
                file_edits={"src/Solver.cs": f"FIXED_ITER_{req.iteration_no}\n"},
                prompt_tokens=150,
                completion_tokens=30,
                gpu_occupancy_sec=0.2,
            )

        def _review_hook(
            run_id: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            rev_count["n"] += 1
            decision = "REQUEST_CHANGES" if cand.iteration_no == 1 else "APPROVE"
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id=f"mock-cg01-{rev_count['n']}",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        decision,
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_mock",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="6" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(
            ["CG01-MOCK"],
            arms=[Arm.G1_SINGLE_NO_CLOUD, Arm.G2_SINGLE_WITH_CLOUD],
            run_prefix="mock",
        )
        done = sched.run_all_queued()
        self.assertEqual(len(done), 2)
        for rec in done:
            self.assertEqual(rec.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(transport.prs), 1)
        pr_info = next(iter(transport.prs.values()))
        self.assertEqual(pr_info["update_count"], 1)


if __name__ == "__main__":
    unittest.main()
