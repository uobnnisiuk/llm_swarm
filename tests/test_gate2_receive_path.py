"""Gate 2 receive-path tests (ADV-1, ADV-2, CG-04) using GitHubCLITransport with stubbed _gh."""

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
    PublishedBranchInfo,
    RemoteComment,
    ReviewFormatError,
    load_reviewer_allowlist,
    parse_structured_review_yaml,
)
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import compute_idem_key, embed_idem_marker
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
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
from orchestrator.scheduler import reconcile_on_startup
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
FREEZE_FILE = REPO_ROOT / "config" / "experiment_freeze.yaml"
ALLOWLIST_FILE = REPO_ROOT / "config" / "reviewer_allowlist.yaml"


def _make_base_snapshot(base_dir: Path, task_id: str) -> tuple[Path, Path, Path]:
    src_repo = base_dir / "src_repo"
    src_repo.mkdir(parents=True)
    (src_repo / "src").mkdir()
    (src_repo / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (src_repo / "tests").mkdir()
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
                    {"name": "Mock build & test", "command": "grep -q FIXED src/Solver.cs"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return snaps, spec_path, profile_path


DEFAULT_TEST_REVIEW_REQUEST_ID = "a" * 24


def _make_review_yaml(
    *,
    candidate_id: str,
    patch_sha: str,
    reviewer_model_id: str = "claude-reviewer",
    review_request_id: str = DEFAULT_TEST_REVIEW_REQUEST_ID,
    decision: str = "APPROVE",
    confidence: str = "high",
    evidence: Any = None,
    findings: list[dict[str, Any]] | None = None,
    token_usage: dict[str, int] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "target_candidate_id": candidate_id,
        "target_patch_sha256": patch_sha,
        "reviewer_model_id": reviewer_model_id,
        "review_request_id": review_request_id,
        "decision": decision,
        "confidence": confidence,
        "findings": findings if findings is not None else [],
        "unresolved_questions": [],
    }
    if evidence is not None:
        payload["evidence"] = evidence
    if token_usage is not None:
        payload["token_usage"] = token_usage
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
            body = ""
            title = ""
            if "--body" in args:
                body = args[args.index("--body") + 1]
            if "--title" in args:
                title = args[args.index("--title") + 1]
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
        return sum(
            1 for body in self.posted_bodies if "Cloud Review Request" in body
        )

    def format_repair_count(self) -> int:
        return sum(
            1 for body in self.posted_bodies if "Review Format Repair Request" in body
        )


class _ReceivePathGitHubCLITransport(GitHubCLITransport):
    """GitHubCLITransport with a deterministic fake publish_candidate_branch for receive-path tests."""

    def __init__(self, isolated_repo: str) -> None:
        super().__init__(isolated_repo)
        self.published_branches: list[dict[str, Any]] = []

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
        info = PublishedBranchInfo(
            head_branch=head_branch,
            base_branch=base_branch,
            base_commit_sha=base_sha,
            head_commit_sha=head_sha,
            pr_diff_sha256=patch_sha,
            sent_patch_sha256=patch_sha,
            is_update=is_update,
        )
        self.published_branches.append(
            {
                "run_id": run_id,
                "task_id": task_id,
                "candidate_id": candidate.candidate_id,
                "head_branch": head_branch,
                "base_branch": base_branch,
                "is_update": is_update,
                "info": info,
            }
        )
        return info


class TestGate2ReceivePath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.snaps, self.spec_path, self.profile_path = _make_base_snapshot(
            self.base, "CAL-01"
        )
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
        self.freeze_cfg = load_experiment_freeze(FREEZE_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _enqueue_g2_run(self, run_id: str) -> None:
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="a" * 64,
                task_id="CAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )

    def _run_hookless_g2(
        self,
        *,
        run_id: str,
        orch_login: str,
        allowlist: dict[str, str],
        on_sleep: Callable[[int, _FakeGHCLI, str], None] | None = None,
        on_list_comments: Callable[[_FakeGHCLI, str, CandidateRecord], None] | None = None,
    ) -> tuple[RunRecord, _FakeGHCLI, list[float]]:
        self._enqueue_g2_run(run_id)
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if on_list_comments is None or not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            on_list_comments(gh, pr_id, cands[-1])

        fake_gh = _FakeGHCLI(
            orch_login=orch_login,
            on_list_comments=_handle_list_comments,
        )
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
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
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        real_sleep = time.sleep
        sleep_args: list[float] = []

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                sleep_args.append(sec)
                if on_sleep is not None:
                    on_sleep(len(sleep_args), fake_gh, run_id)
                return
            real_sleep(sec)

        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            result = sm.execute_run(run_id)
        return result, fake_gh, sleep_args

    def test_a_arbitrary_orch_login_and_delayed_approve(self) -> None:
        """(a) Self-post login is arbitrary (orch-bot); delayed APPROVE -> CLAIMED_VERIFIED."""
        state = {"stage": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if state["stage"] == 0:
                # Also inject an unknown-ID self-like comment carrying swarm-idem marker;
                # ADV-1 requires excluding it even if its comment_id was never recorded.
                gh.add_comment(
                    pr_id,
                    "orch-bot",
                    embed_idem_marker("Orphaned self post", "a" * 24),
                )
                state["stage"] = 1
            elif state["stage"] == 1:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-a",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 2

        res, gh, _ = self._run_hookless_g2(
            run_id="run-a",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-a")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(reviews[0].is_hash_valid, 1)
        self.assertEqual(gh.format_repair_count(), 0)

    def test_b_same_login_semi_auto_fallback(self) -> None:
        """(b) Orchestrator and manual reviewer share same login (allowlisted) -> CLAIMED_VERIFIED."""
        state = {"injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "owner-login",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="gemini-task-agent",
                        review_request_id=compute_idem_key(
                            "run-b",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-b",
            orch_login="owner-login",
            allowlist={"owner-login": "gemini-task-agent"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-b")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "gemini-task-agent")
        self.assertEqual(gh.format_repair_count(), 0)

    def test_c_genuinely_malformed_reply_triggers_format_repair(self) -> None:
        """(c) Malformed reply from allowlisted reviewer triggers format repair request."""
        state = {"malformed_sent": False, "approve_sent": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["malformed_sent"]:
                gh.add_comment(pr_id, "claude-reviewer-bot", "Looks good to me! LGTM!")
                state["malformed_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-c",
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-c",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        cand = self.db.list_candidates_for_run("run-c")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 2)
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].decision, "APPROVE")
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].decision, Gate2Decision.ERROR.value)

    def test_d_stale_approve_mismatched_candidate_id_or_patch_hash_not_recorded_as_decision(
        self,
    ) -> None:
        """(d) APPROVE for old candidate_id or mismatched patch hash is not accepted as decision."""
        # Case 1: candidate_id mismatch (with matching patch hash)
        state1 = {"injected_for_requests": 0}

        def _on_list_comments_cand_mismatch(
            gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord
        ) -> None:
            req_count = gh.review_request_count()
            if req_count <= state1["injected_for_requests"]:
                return
            # Keep posting APPROVE targeting an older candidate_id until stale retries exhaust
            reason = "iter-1" if req_count == 1 else f"stale-hash-rereview-{req_count - 1}"
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id="cand-old-iter0-s1",
                    patch_sha=cand.patch_sha256,
                    reviewer_model_id="claude-reviewer",
                    review_request_id=compute_idem_key(
                        "run-d1",
                        "POST_REVIEW_REQUEST",
                        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:{reason}",
                    ),
                    decision="APPROVE",
                ),
            )
            state1["injected_for_requests"] = req_count

        res1, _, _ = self._run_hookless_g2(
            run_id="run-d1",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments_cand_mismatch,
        )
        self.assertEqual(res1.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cand1 = self.db.list_candidates_for_run("run-d1")[-1]
        self.assertEqual(cand1.gate2_decision, Gate2Decision.STALE_HASH.value)
        self.assertTrue(
            all(r.is_hash_valid == 0 for r in self.db.list_cloud_reviews(cand1.candidate_id))
        )

        # Case 2: patch_sha256 mismatch (with matching candidate_id)
        state2 = {"injected_for_requests": 0}

        def _on_list_comments_hash_mismatch(
            gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord
        ) -> None:
            req_count = gh.review_request_count()
            if req_count <= state2["injected_for_requests"]:
                return
            reason = "iter-1" if req_count == 1 else f"stale-hash-rereview-{req_count - 1}"
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha="0" * 64,
                    reviewer_model_id="claude-reviewer",
                    review_request_id=compute_idem_key(
                        "run-d2",
                        "POST_REVIEW_REQUEST",
                        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:{reason}",
                    ),
                    decision="APPROVE",
                ),
            )
            state2["injected_for_requests"] = req_count

        res2, _, _ = self._run_hookless_g2(
            run_id="run-d2",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments_hash_mismatch,
        )
        self.assertEqual(res2.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cand2 = self.db.list_candidates_for_run("run-d2")[-1]
        self.assertEqual(cand2.gate2_decision, Gate2Decision.STALE_HASH.value)
        self.assertTrue(
            all(r.is_hash_valid == 0 for r in self.db.list_cloud_reviews(cand2.candidate_id))
        )

    def test_e_non_allowlisted_login_and_model_mismatch_ignored(self) -> None:
        """(e) APPROVE from non-allowlisted login (or mismatched model_id) is not treated as review."""
        authorized_comment_id: dict[str, str] = {}
        state = {"stage": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if state["stage"] == 0:
                # Unauthorized login submits well-formed APPROVE -> must be ignored
                gh.add_comment(
                    pr_id,
                    "untrusted-user",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-e",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 1
            elif state["stage"] == 1:
                # Allowlisted login submits wrong self-reported model_id -> must be invalidated
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="spoofed-model",
                        review_request_id=compute_idem_key(
                            "run-e",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 2
            elif state["stage"] == 2:
                # Allowlisted login submits valid APPROVE matching allowlist model_id
                authorized_comment_id["id"] = gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-e",
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 3

        res, gh, _ = self._run_hookless_g2(
            run_id="run-e",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-e")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        # Untrusted login is ignored (no record); allowlisted mismatch is recorded with
        # is_hash_valid=0 and routed to format repair; final valid APPROVE is accepted.
        self.assertEqual(len(reviews), 2)
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].remote_comment_id, authorized_comment_id["id"])
        self.assertEqual(valid_reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(gh.format_repair_count(), 1)

    def test_f_poll_sleep_uses_configured_interval_without_clamping(self) -> None:
        """(f) time.sleep is called with configured poll_interval_sec (15.0, not clamped to 1.0)."""
        self.assertEqual(self.freeze_cfg.cloud_review.poll_interval_sec, 15.0)
        state = {"polls": 0, "injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            state["polls"] += 1
            if state["polls"] >= 2 and not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-f",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, _, sleep_args = self._run_hookless_g2(
            run_id="run-f",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertGreaterEqual(len(sleep_args), 1)
        self.assertTrue(
            all(s == 15.0 for s in sleep_args),
            f"Expected all Gate 2 poll sleeps to be 15.0, got {sleep_args!r}",
        )

    def test_cg04_refute_empty_or_invalid_evidence_triggers_format_repair(self) -> None:
        """CG-04: REFUTE_HYPOTHESIS with empty/invalid evidence goes to format repair, not decision."""
        state = {"invalid_sent": False, "valid_sent": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["invalid_sent"]:
                # Empty evidence -> format error -> format repair request
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-refute",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="REFUTE_HYPOTHESIS",
                        evidence="   ",
                    ),
                )
                state["invalid_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["valid_sent"]:
                # Valid non-empty evidence -> accepted as CLAIMED_REFUTED
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-refute",
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="REFUTE_HYPOTHESIS",
                        evidence="Counterexample: input X=-1 violates invariant Y in Solver.cs:12",
                    ),
                )
                state["valid_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-refute",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_REFUTED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        cand = self.db.list_candidates_for_run("run-refute")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 2)
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].decision, "REFUTE_HYPOTHESIS")
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].decision, Gate2Decision.ERROR.value)

    def test_cg04_strict_field_validation_rejects_whitespace_tabs_newlines_control_chars(
        self,
    ) -> None:
        """CG-04 / SR-05: parsed fields containing spaces, tabs, newlines, or control chars are rejected."""
        base_fields = {
            "schema_version": "v1",
            "target_candidate_id": "cand-1",
            "target_patch_sha256": "a" * 64,
            "reviewer_model_id": "claude-reviewer",
            "review_request_id": DEFAULT_TEST_REVIEW_REQUEST_ID,
            "decision": "APPROVE",
            "confidence": "high",
        }
        tainted_cases = [
            ("target_candidate_id", "cand-1 "),
            ("target_candidate_id", "cand-1\t"),
            ("target_candidate_id", "cand-1\n"),
            ("target_patch_sha256", f" {'a' * 64}"),
            ("target_patch_sha256", f"{'a' * 64}\t"),
            ("decision", "APPROVE\n"),
            ("decision", " APPROVE"),
            ("decision", "APPROVE\x00"),
            ("decision", "APPROVE\x1b"),
            ("confidence", "high\t"),
            ("reviewer_model_id", "claude-reviewer\r"),
            ("schema_version", "v1 "),
        ]
        for field_name, bad_val in tainted_cases:
            payload = dict(base_fields)
            payload[field_name] = bad_val
            body = f"```yaml\n{yaml.safe_dump(payload, sort_keys=False)}```\n"
            with self.subTest(field=field_name, value=bad_val):
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

        # Structurally invalid or missing REFUTE evidence values
        for bad_ev in (None, "", "   \t\n", [], {}, [123], 42, True):
            body = _make_review_yaml(
                candidate_id="cand-1",
                patch_sha="a" * 64,
                decision="REFUTE_HYPOTHESIS",
                evidence=bad_ev,
            )
            with self.subTest(bad_evidence=bad_ev):
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

        # Allowlist YAML loads cleanly
        allowlist = load_reviewer_allowlist(ALLOWLIST_FILE)
        self.assertIsInstance(allowlist, dict)
        self.assertIn("gemini-task-agent", allowlist)

    def test_adv3_model_id_one_char_mismatch_routes_to_format_repair_and_persists(
        self,
    ) -> None:
        """ADV-3: allowlisted login with 1-char model_id mismatch persists raw/DB and returns format_error."""
        self._enqueue_g2_run("run-adv3-eval")
        cand = CandidateRecord(
            candidate_id="cand-run-adv3-eval-i1-s1",
            run_id="run-adv3-eval",
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            patch_path="patches/cand-run-adv3-eval-i1-s1.patch",
            patch_sha256="b" * 64,
            gate1_passed=1,
            gate1_duration_sec=0.1,
            gate1_peak_rss_mib=12.0,
            gate2_decision=Gate2Decision.PENDING.value,
            disposition=CandidateDisposition.PENDING_GATE2.value,
            rejection_reason=None,
            created_at=utc_now_iso(),
        )
        self.db.insert_candidate(cand)

        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        raw_body = _make_review_yaml(
            candidate_id=cand.candidate_id,
            patch_sha=cand.patch_sha256,
            reviewer_model_id="claude-reviewe",  # 1-char mismatch
            decision="APPROVE",
            token_usage={"prompt_tokens": 500, "completion_tokens": 120},
        )
        comment = RemoteComment(
            comment_id="IC_mismatch_1",
            author="claude-reviewer-bot",
            body=raw_body,
            created_at=utc_now_iso(),
        )

        outcome = cloud_client.evaluate_review_comment(
            run_id="run-adv3-eval",
            candidate=cand,
            comment=comment,
            wait_time_sec=1.25,
            expected_review_request_id=DEFAULT_TEST_REVIEW_REQUEST_ID,
        )

        self.assertTrue(outcome.is_authorized)
        self.assertTrue(outcome.is_model_mismatch)
        self.assertFalse(outcome.is_hash_valid)
        self.assertEqual(outcome.gate2_decision, Gate2Decision.ERROR)
        self.assertIsNotNone(outcome.format_error)
        self.assertIn("claude-reviewe", outcome.format_error or "")
        self.assertIn("claude-reviewer", outcome.format_error or "")
        self.assertIsNotNone(outcome.review_record)

        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertEqual(reviews[0].remote_comment_id, "IC_mismatch_1")

        raw_path = self.sync.ledger_repo_dir / reviews[0].raw_review_path
        self.assertTrue(raw_path.is_file())
        self.assertEqual(raw_path.read_text(encoding="utf-8"), raw_body)

    def test_adv3_state_machine_posts_format_repair_on_model_id_mismatch(self) -> None:
        """ADV-3: 1-char model_id mismatch triggers 1 format repair via state machine and does not mix tokens."""
        state = {"mismatch_sent": False, "valid_sent": False}
        mismatch_body_holder: dict[str, str] = {}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["mismatch_sent"]:
                mismatch_body = _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha=cand.patch_sha256,
                    reviewer_model_id="claude-reviewe",  # 1-char mismatch
                    review_request_id=compute_idem_key(
                        "run-adv3-sm",
                        "POST_REVIEW_REQUEST",
                        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                    ),
                    decision="APPROVE",
                    token_usage={"prompt_tokens": 999, "completion_tokens": 888},
                )
                mismatch_body_holder["body"] = mismatch_body
                gh.add_comment(pr_id, "claude-reviewer-bot", mismatch_body)
                state["mismatch_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["valid_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-adv3-sm",
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                        token_usage={"prompt_tokens": 120, "completion_tokens": 30},
                    ),
                )
                state["valid_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-adv3-sm",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        repair_bodies = [
            b for b in gh.posted_bodies if "Review Format Repair Request" in b
        ]
        self.assertEqual(len(repair_bodies), 1)
        self.assertIn("claude-reviewe", repair_bodies[0])
        self.assertIn("claude-reviewer", repair_bodies[0])

        # Mismatched reply tokens (999/888) must not be mixed into run metrics
        self.assertEqual(res.cloud_prompt_tokens, 120)
        self.assertEqual(res.cloud_completion_tokens, 30)

        cand = self.db.list_candidates_for_run("run-adv3-sm")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 2)
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].reviewer_model_id, "claude-reviewer")
        invalid_raw_path = self.sync.ledger_repo_dir / invalid_reviews[0].raw_review_path
        self.assertTrue(invalid_raw_path.is_file())
        self.assertEqual(
            invalid_raw_path.read_text(encoding="utf-8"),
            mismatch_body_holder["body"],
        )
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].reviewer_model_id, "claude-reviewer")

    def test_adv3_review_request_body_includes_expected_reviewer_model_id(self) -> None:
        """ADV-3: post_review_request body specifies expected reviewer_model_id; matching APPROVE unchanged."""
        state = {"injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            "run-adv3-req",
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-adv3-req",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 0)
        request_bodies = [b for b in gh.posted_bodies if "Cloud Review Request" in b]
        self.assertEqual(len(request_bodies), 1)
        self.assertIn("reviewer_model_id", request_bodies[0])
        self.assertIn("claude-reviewer-bot", request_bodies[0])
        self.assertIn("claude-reviewer", request_bodies[0])

        cand = self.db.list_candidates_for_run("run-adv3-req")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")

    def _read_completed_reason(self, run_id: str) -> str:
        audit_path = self.sync.ledger_repo_dir / "audit" / f"{run_id}.jsonl"
        events = [
            json.loads(line)
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        completed = [e for e in events if e.get("event") == "completed_agent_phase"]
        self.assertTrue(completed, f"No completed_agent_phase event found for {run_id}")
        return str(completed[-1].get("reason", ""))

    def _make_hookless_state_machine(
        self,
        *,
        run_id: str,
        cloud_client: CloudReviewClient,
    ) -> RunStateMachine:
        return RunStateMachine(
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
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

    def test_adv3_r2_model_id_mismatch_then_silence_times_out_with_one_repair(
        self,
    ) -> None:
        """SWARM-3 R2(i): model_id mismatch followed by reviewer silence posts 1 repair, records is_hash_valid=0, and times out as BLOCKED_EXTERNAL."""
        clock = {"now": 1000.0}
        state = {"mismatch_sent": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["mismatch_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_sent"] = True

        def _on_sleep(_sleep_count: int, _gh: _FakeGHCLI, _run_id: str) -> None:
            clock["now"] += 500.0

        with patch(
            "orchestrator.state_machine.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            res, gh, _ = self._run_hookless_g2(
                run_id="run-adv3-r2-silent",
                orch_login="orch-bot",
                allowlist={"claude-reviewer-bot": "claude-reviewer"},
                on_sleep=_on_sleep,
                on_list_comments=_on_list_comments,
            )

        self.assertEqual(res.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        reason = self._read_completed_reason("run-adv3-r2-silent")
        self.assertIn("timed out", reason.lower())
        self.assertEqual(gh.format_repair_count(), 1)
        cand = self.db.list_candidates_for_run("run-adv3-r2-silent")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")

    def test_adv3_r2_repeated_model_id_mismatch_exceeds_format_error_limit(
        self,
    ) -> None:
        """SWARM-3 R2(ii): repeated model_id mismatch terminates via format error limit, not timeout."""
        max_repairs = self.freeze_cfg.cloud_review.max_format_repair_requests
        state = {"sent": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if state["sent"] <= gh.format_repair_count():
                state["sent"] += 1
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id=f"wrong-model-{state['sent']}",
                        decision="APPROVE",
                    ),
                )

        res, gh, _ = self._run_hookless_g2(
            run_id="run-adv3-r2-limit",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )

        self.assertEqual(res.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        reason = self._read_completed_reason("run-adv3-r2-limit")
        self.assertIn("format errors exceeded limit", reason)
        self.assertNotIn("timed out", reason.lower())
        self.assertEqual(gh.format_repair_count(), max_repairs)
        cand = self.db.list_candidates_for_run("run-adv3-r2-limit")[-1]
        self.assertEqual(cand.gate2_decision, Gate2Decision.ERROR.value)
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), max_repairs + 1)
        self.assertTrue(all(r.is_hash_valid == 0 for r in reviews))

    def test_adv4_crash_during_format_repair_post_resumes_and_commits_op(
        self,
    ) -> None:
        """SWARM-ADV-4(iii): crash during POST_FORMAT_REPAIR resumes, posts 1 repair, and commits op.

        Note: format repair counters are recounted on re-evaluation after resume (ADV-4 spec).
        """
        run_id = "run-adv4-repair-crash"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"mismatch_sent": False, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if not state["mismatch_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        orig_post_comment = transport.post_comment

        def _crash_on_repair_post_comment(pr_id: str, body: str) -> str:
            if "Review Format Repair Request" in body and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_comment(pr_id, body)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                transport, "post_comment", side_effect=_crash_on_repair_post_comment
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 0)
        repair_ops_after_crash = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_crash), 1)
        self.assertEqual(
            repair_ops_after_crash[0]["status"], ExternalOpStatus.PENDING.value
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair_ops_after_resume = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_resume), 1)
        self.assertEqual(
            repair_ops_after_resume[0]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(repair_ops_after_resume[0]["remote_id"])

    def test_adv4_crash_during_stale_hash_rereview_post_resumes_and_commits_op(
        self,
    ) -> None:
        """SWARM-ADV-4(iv): crash during STALE_HASH re-review POST_REVIEW_REQUEST resumes, posts 1 re-review, and commits op.

        Note: stale-hash re-review counters are recounted on re-evaluation after resume (ADV-4 spec).
        """
        run_id = "run-adv4-stale-crash"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"stale_sent": False, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if not state["stale_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="0" * 64,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stale_sent"] = True
            elif gh.review_request_count() >= 2 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:stale-hash-rereview-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        orig_post_comment = transport.post_comment

        def _crash_on_rereview_post_comment(pr_id: str, body: str) -> str:
            if "stale-hash-rereview-" in body and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_comment(pr_id, body)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                transport, "post_comment", side_effect=_crash_on_rereview_post_comment
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.review_request_count(), 1)
        rereview_ops_after_crash = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_crash), 1)
        self.assertEqual(
            rereview_ops_after_crash[0]["status"], ExternalOpStatus.PENDING.value
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        rereview_bodies = [
            b for b in fake_gh.posted_bodies if "stale-hash-rereview-" in b
        ]
        self.assertEqual(len(rereview_bodies), 1)
        self.assertEqual(fake_gh.review_request_count(), 2)
        rereview_ops_after_resume = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_resume), 1)
        self.assertEqual(
            rereview_ops_after_resume[0]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(rereview_ops_after_resume[0]["remote_id"])

    def test_adv4_crash_during_second_format_repair_post_resumes_and_commits_op(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (A): crash during 2nd POST_FORMAT_REPAIR resumes, posts 2nd repair, commits op, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-repair2-crash"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"mismatch_count": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["mismatch_count"] == 0:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_count"] = 1
            elif gh.format_repair_count() == 1 and state["mismatch_count"] == 1:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe-2",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_count"] = 2
            elif gh.format_repair_count() >= 2 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        orig_post_comment = transport.post_comment

        def _crash_on_second_repair_post_comment(pr_id: str, body: str) -> str:
            if "Review Format Repair Request (#2)" in body and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_comment(pr_id, body)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                transport,
                "post_comment",
                side_effect=_crash_on_second_repair_post_comment,
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair_ops_after_crash = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR' ORDER BY created_at, idem_key",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_crash), 2)
        status_by_suffix = {
            str(op["target_ref"]).split(":", 2)[2]: op["status"]
            for op in repair_ops_after_crash
        }
        self.assertEqual(status_by_suffix.get("repair-1"), ExternalOpStatus.COMMITTED.value)
        self.assertEqual(status_by_suffix.get("repair-2"), ExternalOpStatus.PENDING.value)

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 2)
        repair2_bodies = [
            b for b in fake_gh.posted_bodies if "Review Format Repair Request (#2)" in b
        ]
        self.assertEqual(len(repair2_bodies), 1)
        repair_ops_after_resume = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR' ORDER BY created_at, idem_key",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_resume), 2)
        ops_by_suffix = {
            str(op["target_ref"]).split(":", 2)[2]: op for op in repair_ops_after_resume
        }
        self.assertEqual(
            ops_by_suffix["repair-2"]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(ops_by_suffix["repair-2"]["remote_id"])

    def test_adv4_crash_during_second_stale_hash_rereview_post_resumes_and_commits_op(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (B): crash during 2nd STALE_HASH re-review resumes, posts 2nd re-review, commits op, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-stale2-crash"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"stale_count": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["stale_count"] == 0:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="0" * 64,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stale_count"] = 1
            elif gh.review_request_count() == 2 and state["stale_count"] == 1:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="1" * 64,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stale_count"] = 2
            elif gh.review_request_count() >= 3 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:stale-hash-rereview-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        orig_post_comment = transport.post_comment

        def _crash_on_second_rereview_post_comment(pr_id: str, body: str) -> str:
            if "stale-hash-rereview-2" in body and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_comment(pr_id, body)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                transport,
                "post_comment",
                side_effect=_crash_on_second_rereview_post_comment,
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.review_request_count(), 2)
        rereview_ops_after_crash = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST' ORDER BY created_at, idem_key",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_crash), 2)
        status_by_reason = {
            str(op["target_ref"]).split(":", 2)[2]: op["status"]
            for op in rereview_ops_after_crash
        }
        self.assertEqual(
            status_by_reason.get("stale-hash-rereview-1"),
            ExternalOpStatus.COMMITTED.value,
        )
        self.assertEqual(
            status_by_reason.get("stale-hash-rereview-2"),
            ExternalOpStatus.PENDING.value,
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        rereview2_bodies = [
            b for b in fake_gh.posted_bodies if "stale-hash-rereview-2" in b
        ]
        self.assertEqual(len(rereview2_bodies), 1)
        self.assertEqual(fake_gh.review_request_count(), 3)
        rereview_ops_after_resume = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST' ORDER BY created_at, idem_key",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_resume), 2)
        ops_by_reason = {
            str(op["target_ref"]).split(":", 2)[2]: op
            for op in rereview_ops_after_resume
        }
        self.assertEqual(
            ops_by_reason["stale-hash-rereview-2"]["status"],
            ExternalOpStatus.COMMITTED.value,
        )
        self.assertTrue(ops_by_reason["stale-hash-rereview-2"]["remote_id"])

    def test_adv4_crash_while_waiting_after_first_format_repair_resumes_and_posts_second(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (C): crash while waiting after 1st format repair resumes, handles 2nd mismatch by posting 2nd repair, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-wait-after-repair1"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"mismatch_count": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["mismatch_count"] == 0:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_count"] = 1
            elif (
                state["crashed"]
                and gh.format_repair_count() == 1
                and state["mismatch_count"] == 1
            ):
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe-2",
                        decision="APPROVE",
                    ),
                )
                state["mismatch_count"] = 2
            elif gh.format_repair_count() >= 2 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                if fake_gh.format_repair_count() >= 1 and not state["crashed"]:
                    state["crashed"] = True
                    raise SystemExit(137)
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair_ops_after_crash = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_crash), 1)
        self.assertEqual(
            repair_ops_after_crash[0]["status"], ExternalOpStatus.COMMITTED.value
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 2)
        repair2_bodies = [
            b for b in fake_gh.posted_bodies if "Review Format Repair Request (#2)" in b
        ]
        self.assertEqual(len(repair2_bodies), 1)
        repair_ops_after_resume = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_resume), 2)
        self.assertTrue(
            all(
                op["status"] == ExternalOpStatus.COMMITTED.value
                for op in repair_ops_after_resume
            )
        )

    def test_adv4_crash_while_waiting_after_first_stale_hash_rereview_resumes_and_posts_second(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (D): crash while waiting after 1st STALE_HASH re-review resumes, handles 2nd mismatch by posting 2nd re-review, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-wait-after-stale1"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"stale_count": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["stale_count"] == 0:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="0" * 64,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stale_count"] = 1
            elif (
                state["crashed"]
                and gh.review_request_count() == 2
                and state["stale_count"] == 1
            ):
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="1" * 64,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stale_count"] = 2
            elif gh.review_request_count() >= 3 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:stale-hash-rereview-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                if fake_gh.review_request_count() >= 2 and not state["crashed"]:
                    state["crashed"] = True
                    raise SystemExit(137)
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.review_request_count(), 2)
        rereview_ops_after_crash = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_crash), 1)
        self.assertEqual(
            rereview_ops_after_crash[0]["status"], ExternalOpStatus.COMMITTED.value
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        rereview2_bodies = [
            b for b in fake_gh.posted_bodies if "stale-hash-rereview-2" in b
        ]
        self.assertEqual(len(rereview2_bodies), 1)
        self.assertEqual(fake_gh.review_request_count(), 3)
        rereview_ops_after_resume = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_resume), 2)
        self.assertTrue(
            all(
                op["status"] == ExternalOpStatus.COMMITTED.value
                for op in rereview_ops_after_resume
            )
        )

    def test_adv4_reevaluation_after_resume_does_not_duplicate_cloud_review_rows(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (E): re-evaluating a requeued remote_comment_id after resume keeps a single cloud_reviews row."""
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}

        # Case 1: model_id mismatch re-evaluated after crash during 1st format repair post
        with self.subTest(case="format_repair_reevaluation"):
            run_id = "run-adv4-dedup-repair"
            self._enqueue_g2_run(run_id)
            transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
            state: dict[str, Any] = {
                "mismatch_comment_id": None,
                "approve_sent": False,
                "crashed": False,
            }

            def _handle_list_comments_repair(gh: _FakeGHCLI, pr_id: str) -> None:
                if not gh.has_review_request():
                    return
                cands = self.db.list_candidates_for_run(run_id)
                if not cands:
                    return
                cand = cands[-1]
                if state["mismatch_comment_id"] is None:
                    state["mismatch_comment_id"] = gh.add_comment(
                        pr_id,
                        "claude-reviewer-bot",
                        _make_review_yaml(
                            candidate_id=cand.candidate_id,
                            patch_sha=cand.patch_sha256,
                            reviewer_model_id="claude-reviewe",
                            decision="APPROVE",
                        ),
                    )
                elif gh.format_repair_count() >= 1 and not state["approve_sent"]:
                    gh.add_comment(
                        pr_id,
                        "claude-reviewer-bot",
                        _make_review_yaml(
                            candidate_id=cand.candidate_id,
                            patch_sha=cand.patch_sha256,
                            reviewer_model_id="claude-reviewer",
                            review_request_id=compute_idem_key(
                                run_id,
                                "POST_FORMAT_REPAIR",
                                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                            ),
                            decision="APPROVE",
                        ),
                    )
                    state["approve_sent"] = True

            fake_gh = _FakeGHCLI(
                orch_login="orch-bot",
                on_list_comments=_handle_list_comments_repair,
            )
            real_sleep = time.sleep

            def _fake_sleep_repair(sec: float) -> None:
                if fake_gh.in_gate2_polling:
                    return
                real_sleep(sec)

            orig_post_comment = transport.post_comment

            def _crash_on_repair(pr_id: str, body: str) -> str:
                if "Review Format Repair Request" in body and not state["crashed"]:
                    state["crashed"] = True
                    raise SystemExit(137)
                return orig_post_comment(pr_id, body)

            cc1 = CloudReviewClient(
                self.db,
                transport,
                self.sync.ledger_repo_dir,
                reviewer_allowlist=allowlist,
            )
            sm1 = self._make_hookless_state_machine(run_id=run_id, cloud_client=cc1)
            with (
                patch.object(transport, "_gh", side_effect=fake_gh),
                patch.object(transport, "post_comment", side_effect=_crash_on_repair),
                patch(
                    "orchestrator.state_machine.time.sleep",
                    side_effect=_fake_sleep_repair,
                ),
            ):
                with self.assertRaises(SystemExit):
                    sm1.execute_run(run_id)

            cand = self.db.list_candidates_for_run(run_id)[-1]
            before_rows = [
                r
                for r in self.db.list_cloud_reviews(cand.candidate_id)
                if r.remote_comment_id == state["mismatch_comment_id"]
            ]
            self.assertEqual(len(before_rows), 1)
            original_review_id = before_rows[0].review_id
            original_raw_path = before_rows[0].raw_review_path

            cc2 = CloudReviewClient(
                self.db,
                transport,
                self.sync.ledger_repo_dir,
                reviewer_allowlist=allowlist,
            )
            sm2 = self._make_hookless_state_machine(run_id=run_id, cloud_client=cc2)
            with (
                patch.object(transport, "_gh", side_effect=fake_gh),
                patch(
                    "orchestrator.state_machine.time.sleep",
                    side_effect=_fake_sleep_repair,
                ),
            ):
                reconcile_on_startup(self.db, self.sync, cloud_client=cc2)
                res = sm2.execute_run(run_id)

            self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
            after_rows = [
                r
                for r in self.db.list_cloud_reviews(cand.candidate_id)
                if r.remote_comment_id == state["mismatch_comment_id"]
            ]
            self.assertEqual(len(after_rows), 1)
            self.assertEqual(after_rows[0].review_id, original_review_id)
            self.assertEqual(after_rows[0].raw_review_path, original_raw_path)

        # Case 2: STALE_HASH comment re-evaluated after crash during 1st stale-hash re-review post
        with self.subTest(case="stale_hash_reevaluation"):
            run_id = "run-adv4-dedup-stale"
            self._enqueue_g2_run(run_id)
            transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
            state_stale: dict[str, Any] = {
                "stale_comment_id": None,
                "approve_sent": False,
                "crashed": False,
            }

            def _handle_list_comments_stale(gh: _FakeGHCLI, pr_id: str) -> None:
                if not gh.has_review_request():
                    return
                cands = self.db.list_candidates_for_run(run_id)
                if not cands:
                    return
                cand = cands[-1]
                if state_stale["stale_comment_id"] is None:
                    state_stale["stale_comment_id"] = gh.add_comment(
                        pr_id,
                        "claude-reviewer-bot",
                        _make_review_yaml(
                            candidate_id=cand.candidate_id,
                            patch_sha="0" * 64,
                            reviewer_model_id="claude-reviewer",
                            decision="APPROVE",
                        ),
                    )
                elif gh.review_request_count() >= 2 and not state_stale["approve_sent"]:
                    gh.add_comment(
                        pr_id,
                        "claude-reviewer-bot",
                        _make_review_yaml(
                            candidate_id=cand.candidate_id,
                            patch_sha=cand.patch_sha256,
                            reviewer_model_id="claude-reviewer",
                            review_request_id=compute_idem_key(
                                run_id,
                                "POST_REVIEW_REQUEST",
                                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:stale-hash-rereview-1",
                            ),
                            decision="APPROVE",
                        ),
                    )
                    state_stale["approve_sent"] = True

            fake_gh_stale = _FakeGHCLI(
                orch_login="orch-bot",
                on_list_comments=_handle_list_comments_stale,
            )
            real_sleep = time.sleep

            def _fake_sleep_stale(sec: float) -> None:
                if fake_gh_stale.in_gate2_polling:
                    return
                real_sleep(sec)

            orig_post_comment_stale = transport.post_comment

            def _crash_on_rereview(pr_id: str, body: str) -> str:
                if "stale-hash-rereview-" in body and not state_stale["crashed"]:
                    state_stale["crashed"] = True
                    raise SystemExit(137)
                return orig_post_comment_stale(pr_id, body)

            cc1 = CloudReviewClient(
                self.db,
                transport,
                self.sync.ledger_repo_dir,
                reviewer_allowlist=allowlist,
            )
            sm1 = self._make_hookless_state_machine(run_id=run_id, cloud_client=cc1)
            with (
                patch.object(transport, "_gh", side_effect=fake_gh_stale),
                patch.object(
                    transport, "post_comment", side_effect=_crash_on_rereview
                ),
                patch(
                    "orchestrator.state_machine.time.sleep",
                    side_effect=_fake_sleep_stale,
                ),
            ):
                with self.assertRaises(SystemExit):
                    sm1.execute_run(run_id)

            cand = self.db.list_candidates_for_run(run_id)[-1]
            before_rows = [
                r
                for r in self.db.list_cloud_reviews(cand.candidate_id)
                if r.remote_comment_id == state_stale["stale_comment_id"]
            ]
            self.assertEqual(len(before_rows), 1)
            original_review_id = before_rows[0].review_id
            original_raw_path = before_rows[0].raw_review_path

            cc2 = CloudReviewClient(
                self.db,
                transport,
                self.sync.ledger_repo_dir,
                reviewer_allowlist=allowlist,
            )
            sm2 = self._make_hookless_state_machine(run_id=run_id, cloud_client=cc2)
            with (
                patch.object(transport, "_gh", side_effect=fake_gh_stale),
                patch(
                    "orchestrator.state_machine.time.sleep",
                    side_effect=_fake_sleep_stale,
                ),
            ):
                reconcile_on_startup(self.db, self.sync, cloud_client=cc2)
                res = sm2.execute_run(run_id)

            self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
            after_rows = [
                r
                for r in self.db.list_cloud_reviews(cand.candidate_id)
                if r.remote_comment_id == state_stale["stale_comment_id"]
            ]
            self.assertEqual(len(after_rows), 1)
            self.assertEqual(after_rows[0].review_id, original_review_id)
            self.assertEqual(after_rows[0].raw_review_path, original_raw_path)

    def test_adv4_malformed_yaml_twice_crash_while_waiting_after_repair2_resumes_to_verified(
        self,
    ) -> None:
        """SWARM-ADV-4 regression (m2): 2 malformed YAML replies + crash while waiting after repair #2 resumes without double-counting and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-malformed-m2"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        malformed_yaml = "```yaml\ntarget_candidate_id: [broken\n```\n"
        state = {"malformed_count": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["malformed_count"] == 0:
                gh.add_comment(pr_id, "claude-reviewer-bot", malformed_yaml)
                state["malformed_count"] = 1
            elif gh.format_repair_count() == 1 and state["malformed_count"] == 1:
                gh.add_comment(pr_id, "claude-reviewer-bot", malformed_yaml)
                state["malformed_count"] = 2
            elif (
                state["crashed"]
                and gh.format_repair_count() == 2
                and not state["approve_sent"]
            ):
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                if fake_gh.format_repair_count() >= 2 and not state["crashed"]:
                    state["crashed"] = True
                    raise SystemExit(137)
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 2)

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 2)
        cand = self.db.list_candidates_for_run(run_id)[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 3)
        self.assertEqual(
            len([r for r in reviews if r.is_hash_valid == 0 and r.decision == Gate2Decision.ERROR.value]),
            2,
        )
        self.assertEqual(
            len([r for r in reviews if r.is_hash_valid == 1 and r.decision == "APPROVE"]),
            1,
        )

    def test_adv4_model_mismatch_then_malformed_crash_during_repair2_post_resumes_to_verified(
        self,
    ) -> None:
        """SWARM-ADV-4 regression (m3): model mismatch -> malformed YAML -> crash during repair #2 post -> resume commits repair #2 once and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-malformed-m3"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        malformed_yaml = "```yaml\ntarget_candidate_id: [broken\n```\n"
        state = {"stage": 0, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if state["stage"] == 0:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewe",
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 1
            elif gh.format_repair_count() == 1 and state["stage"] == 1:
                gh.add_comment(pr_id, "claude-reviewer-bot", malformed_yaml)
                state["stage"] = 2
            elif gh.format_repair_count() >= 2 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-2",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        orig_post_comment = transport.post_comment

        def _crash_on_second_repair_post_comment(pr_id: str, body: str) -> str:
            if "Review Format Repair Request (#2)" in body and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_comment(pr_id, body)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                transport,
                "post_comment",
                side_effect=_crash_on_second_repair_post_comment,
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair_ops_after_crash = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR' ORDER BY created_at, idem_key",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_crash), 2)
        status_by_repair = {
            str(op["target_ref"]).split(":", 2)[2]: op["status"]
            for op in repair_ops_after_crash
        }
        self.assertEqual(
            status_by_repair.get("repair-1"), ExternalOpStatus.COMMITTED.value
        )
        self.assertEqual(
            status_by_repair.get("repair-2"), ExternalOpStatus.PENDING.value
        )

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        repair2_bodies = [
            b for b in fake_gh.posted_bodies if "Review Format Repair Request (#2)" in b
        ]
        self.assertEqual(len(repair2_bodies), 1)
        self.assertEqual(fake_gh.format_repair_count(), 2)
        repair_ops_after_resume = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR' ORDER BY created_at, idem_key",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_resume), 2)
        ops_by_repair = {
            str(op["target_ref"]).split(":", 2)[2]: op
            for op in repair_ops_after_resume
        }
        self.assertEqual(
            ops_by_repair["repair-2"]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(ops_by_repair["repair-2"]["remote_id"])

    def test_adv4_malformed_yaml_once_crash_while_waiting_after_repair1_resumes_without_extra_repair(
        self,
    ) -> None:
        """SWARM-ADV-4 regression (m1): 1 malformed YAML reply + crash while waiting after repair #1 resumes and reaches CLAIMED_VERIFIED without posting repair #2."""
        run_id = "run-adv4-malformed-m1"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        malformed_yaml = "```yaml\ntarget_candidate_id: [broken\n```\n"
        state = {"malformed_sent": False, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if not state["malformed_sent"]:
                gh.add_comment(pr_id, "claude-reviewer-bot", malformed_yaml)
                state["malformed_sent"] = True
            elif (
                state["crashed"]
                and gh.format_repair_count() == 1
                and not state["approve_sent"]
            ):
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                if fake_gh.format_repair_count() >= 1 and not state["crashed"]:
                    state["crashed"] = True
                    raise SystemExit(137)
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit):
                sm1.execute_run(run_id)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 1)

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair2_bodies = [
            b for b in fake_gh.posted_bodies if "Review Format Repair Request (#2)" in b
        ]
        self.assertEqual(len(repair2_bodies), 0)

    def test_adv4_crash_between_malformed_record_and_repair_op_creation_resumes_to_verified(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (W1): crash after recording malformed YAML but before creating POST_FORMAT_REPAIR op resumes, posts repair #1 once, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-crash-window-malformed"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        malformed_yaml = "```yaml\ntarget_candidate_id: [broken\n```\n"
        state = {"malformed_sent": False, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if not state["malformed_sent"]:
                gh.add_comment(pr_id, "claude-reviewer-bot", malformed_yaml)
                state["malformed_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_FORMAT_REPAIR",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:repair-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        orig_post_format_repair = cloud_client1.post_format_repair_request

        def _crash_before_repair_op(*args: Any, **kwargs: Any) -> str:
            if not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_format_repair(*args, **kwargs)

        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                cloud_client1,
                "post_format_repair_request",
                side_effect=_crash_before_repair_op,
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit) as ctx:
                sm1.execute_run(run_id)
        self.assertEqual(ctx.exception.code, 137)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.format_repair_count(), 0)
        cand = self.db.list_candidates_for_run(run_id)[-1]
        reviews_after_crash = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews_after_crash), 1)
        self.assertEqual(reviews_after_crash[0].is_hash_valid, 0)
        self.assertEqual(reviews_after_crash[0].decision, Gate2Decision.ERROR.value)
        repair_ops_after_crash = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_crash), 0)

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.format_repair_count(), 1)
        repair_ops_after_resume = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_FORMAT_REPAIR'",
            (run_id,),
        ).fetchall()
        self.assertEqual(len(repair_ops_after_resume), 1)
        self.assertEqual(
            repair_ops_after_resume[0]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(repair_ops_after_resume[0]["remote_id"])
        reviews_after_resume = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews_after_resume), 2)
        self.assertEqual(
            len([r for r in reviews_after_resume if r.is_hash_valid == 0]), 1
        )
        self.assertEqual(
            len([r for r in reviews_after_resume if r.is_hash_valid == 1]), 1
        )

    def test_adv4_crash_between_stale_hash_record_and_rereview_op_creation_resumes_to_verified(
        self,
    ) -> None:
        """SWARM-ADV-4 residual (W2): crash after recording STALE_HASH review but before creating stale-hash-rereview op resumes, posts re-review #1 once, and reaches CLAIMED_VERIFIED."""
        run_id = "run-adv4-crash-window-stale"
        self._enqueue_g2_run(run_id)
        allowlist = {"claude-reviewer-bot": "claude-reviewer"}
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        state = {"stale_sent": False, "approve_sent": False, "crashed": False}

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            cand = cands[-1]
            if not state["stale_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha="0" * 64,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["stale_sent"] = True
            elif gh.review_request_count() >= 2 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        review_request_id=compute_idem_key(
                            run_id,
                            "POST_REVIEW_REQUEST",
                            f"{cand.candidate_id}:{cand.patch_sha256[:12]}:stale-hash-rereview-1",
                        ),
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        fake_gh = _FakeGHCLI(
            orch_login="orch-bot",
            on_list_comments=_handle_list_comments,
        )
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                return
            real_sleep(sec)

        cloud_client1 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        orig_post_review_request = cloud_client1.post_review_request

        def _crash_before_stale_rereview_op(*args: Any, **kwargs: Any) -> str:
            reason = str(kwargs.get("reason", ""))
            if reason.startswith("stale-hash-rereview-") and not state["crashed"]:
                state["crashed"] = True
                raise SystemExit(137)
            return orig_post_review_request(*args, **kwargs)

        sm1 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client1
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch.object(
                cloud_client1,
                "post_review_request",
                side_effect=_crash_before_stale_rereview_op,
            ),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            with self.assertRaises(SystemExit) as ctx:
                sm1.execute_run(run_id)
        self.assertEqual(ctx.exception.code, 137)

        self.assertTrue(state["crashed"])
        self.assertEqual(fake_gh.review_request_count(), 1)
        cand = self.db.list_candidates_for_run(run_id)[-1]
        reviews_after_crash = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews_after_crash), 1)
        self.assertEqual(reviews_after_crash[0].is_hash_valid, 0)
        rereview_ops_after_crash = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_crash), 0)

        cloud_client2 = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm2 = self._make_hookless_state_machine(
            run_id=run_id, cloud_client=cloud_client2
        )
        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client2)
            res = sm2.execute_run(run_id)

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(fake_gh.review_request_count(), 2)
        rereview1_bodies = [
            b for b in fake_gh.posted_bodies if "stale-hash-rereview-1" in b
        ]
        self.assertEqual(len(rereview1_bodies), 1)
        rereview_ops_after_resume = [
            op
            for op in self.db._conn.execute(
                "SELECT * FROM external_ops WHERE run_id = ? AND logical_op_type = 'POST_REVIEW_REQUEST'",
                (run_id,),
            ).fetchall()
            if ":stale-hash-rereview-" in str(op["target_ref"])
        ]
        self.assertEqual(len(rereview_ops_after_resume), 1)
        self.assertEqual(
            rereview_ops_after_resume[0]["status"], ExternalOpStatus.COMMITTED.value
        )
        self.assertTrue(rereview_ops_after_resume[0]["remote_id"])
        reviews_after_resume = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews_after_resume), 2)
        self.assertEqual(
            len([r for r in reviews_after_resume if r.is_hash_valid == 0]), 1
        )
        self.assertEqual(
            len([r for r in reviews_after_resume if r.is_hash_valid == 1]), 1
        )


if __name__ == "__main__":
    unittest.main()
