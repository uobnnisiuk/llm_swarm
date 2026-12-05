"""Async Cloud AI Review client over isolated Private GitHub PRs with strict patch SHA-256 binding.

Reference: DESIGN.md Section 6.2, IMPLEMENTATION_PLAN.md Step 3, ACCEPTANCE_TESTS.md AT-11, AT-12.
No paid API keys assumed; GitHub PR/comment async bus is the default transport.
"""

from __future__ import annotations

import abc
import json
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from orchestrator.config import assert_not_production_repo
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.idempotency import (
    FatalExternalError,
    IdempotentOpExecutor,
    TransientExternalError,
    embed_idem_marker,
    extract_idem_marker,
)
from orchestrator.models import CandidateRecord, CloudReviewRecord, Gate2Decision

YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
VALID_REVIEW_DECISIONS = frozenset({"APPROVE", "REQUEST_CHANGES", "REFUTE_HYPOTHESIS"})
VALID_CONFIDENCES = frozenset({"high", "medium", "low"})


class ReviewFormatError(ValueError):
    """Raised when a cloud reviewer comment cannot be parsed into schema v1 YAML."""


@dataclass
class RemoteComment:
    comment_id: str
    author: str
    body: str
    created_at: str


@dataclass
class ParsedCloudReview:
    schema_version: str
    target_candidate_id: str
    target_patch_sha256: str
    reviewer_model_id: str
    decision: str
    confidence: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    token_usage_available: bool = False


@dataclass
class ReviewEvaluationOutcome:
    gate2_decision: Gate2Decision
    is_hash_valid: bool
    review_record: CloudReviewRecord | None = None
    parsed_review: ParsedCloudReview | None = None
    requires_rereview: bool = False
    format_error: str | None = None
    feedback_summary: str = ""
    evidence_ref: str | None = None


def parse_structured_review_yaml(comment_body: str) -> ParsedCloudReview:
    """Parse and validate a schema v1 YAML review block per DESIGN.md Section 6.2."""
    match = YAML_FENCE_RE.search(comment_body or "")
    yaml_text = match.group(1) if match else (comment_body or "").strip()
    if not yaml_text:
        raise ReviewFormatError("Empty review comment body")
    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ReviewFormatError(f"YAML syntax error: {exc}") from exc
    if not isinstance(data, dict):
        raise ReviewFormatError("Review YAML must be a mapping")

    required = (
        "schema_version",
        "target_candidate_id",
        "target_patch_sha256",
        "reviewer_model_id",
        "decision",
        "confidence",
    )
    missing = [k for k in required if not data.get(k)]
    if missing:
        raise ReviewFormatError(f"Missing required review fields: {missing}")

    if str(data["schema_version"]) != "v1":
        raise ReviewFormatError(f"Unsupported schema_version: {data['schema_version']!r}")

    decision = str(data["decision"]).strip()
    if decision not in VALID_REVIEW_DECISIONS:
        raise ReviewFormatError(f"Invalid decision: {decision!r}")

    confidence = str(data["confidence"]).strip().lower()
    if confidence not in VALID_CONFIDENCES:
        raise ReviewFormatError(f"Invalid confidence: {confidence!r}")

    findings = data.get("findings")
    if findings is None:
        findings = []
    if not isinstance(findings, list):
        raise ReviewFormatError("'findings' must be a list")

    unresolved = data.get("unresolved_questions")
    if unresolved is None:
        unresolved = []
    if not isinstance(unresolved, list):
        raise ReviewFormatError("'unresolved_questions' must be a list")

    usage = data.get("token_usage") or {}
    token_avail = isinstance(usage, dict) and (
        "prompt_tokens" in usage or "completion_tokens" in usage
    )
    prompt_tokens = int(usage.get("prompt_tokens", 0)) if token_avail else 0
    completion_tokens = int(usage.get("completion_tokens", 0)) if token_avail else 0

    return ParsedCloudReview(
        schema_version="v1",
        target_candidate_id=str(data["target_candidate_id"]).strip(),
        target_patch_sha256=str(data["target_patch_sha256"]).strip().lower(),
        reviewer_model_id=str(data["reviewer_model_id"]).strip(),
        decision=decision,
        confidence=confidence,
        findings=[dict(f) for f in findings if isinstance(f, dict)],
        unresolved_questions=[str(q) for q in unresolved],
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        token_usage_available=token_avail,
    )


class CloudReviewTransport(abc.ABC):
    """Transport abstraction for isolated Private GitHub PR communication."""

    @abc.abstractmethod
    def find_pr_by_idem_key(self, idem_key: str) -> str | None:
        ...

    @abc.abstractmethod
    def create_pr(self, title: str, body: str, head_branch: str, base_branch: str, labels: list[str]) -> str:
        ...

    @abc.abstractmethod
    def find_comment_by_idem_key(self, pr_id: str, idem_key: str) -> str | None:
        ...

    @abc.abstractmethod
    def post_comment(self, pr_id: str, body: str) -> str:
        ...

    @abc.abstractmethod
    def list_comments(self, pr_id: str) -> list[RemoteComment]:
        ...


class GitHubCLITransport(CloudReviewTransport):
    """Production async transport using `gh` CLI against an isolated Private repository."""

    def __init__(self, isolated_repo: str) -> None:
        if not isolated_repo:
            raise ValueError("isolated_repo must be configured for GitHubCLITransport")
        assert_not_production_repo(isolated_repo)
        self.isolated_repo = isolated_repo

    def _gh(self, *args: str) -> str:
        res = subprocess.run(
            ["gh", *args, "-R", self.isolated_repo],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            err = res.stderr.strip()
            if "authentication" in err.lower() or "401" in err or "403" in err:
                raise FatalExternalError(f"gh auth/permission error: {err}")
            raise TransientExternalError(f"gh command failed ({res.returncode}): {err}")
        return res.stdout

    def find_pr_by_idem_key(self, idem_key: str) -> str | None:
        out = self._gh("pr", "list", "--state", "all", "--json", "number,body", "--limit", "100")
        for pr in json.loads(out):
            if extract_idem_marker(pr.get("body", "")) == idem_key:
                return str(pr["number"])
        return None

    def create_pr(
        self, title: str, body: str, head_branch: str, base_branch: str, labels: list[str]
    ) -> str:
        args = [
            "pr", "create",
            "--title", title,
            "--body", body,
            "--head", head_branch,
            "--base", base_branch,
        ]
        for lbl in labels:
            args.extend(["--label", lbl])
        out = self._gh(*args).strip()
        # gh pr create returns URL ending in /pull/<number>
        m = re.search(r"/pull/(\d+)", out)
        return m.group(1) if m else out

    def find_comment_by_idem_key(self, pr_id: str, idem_key: str) -> str | None:
        for c in self.list_comments(pr_id):
            if extract_idem_marker(c.body) == idem_key:
                return c.comment_id
        return None

    def post_comment(self, pr_id: str, body: str) -> str:
        self._gh("pr", "comment", str(pr_id), "--body", body)
        marker = extract_idem_marker(body)
        if marker:
            found = self.find_comment_by_idem_key(pr_id, marker)
            if found:
                return found
        comments = self.list_comments(pr_id)
        return comments[-1].comment_id if comments else f"comment-{uuid.uuid4().hex[:8]}"

    def list_comments(self, pr_id: str) -> list[RemoteComment]:
        out = self._gh("pr", "view", str(pr_id), "--json", "comments")
        data = json.loads(out)
        results: list[RemoteComment] = []
        for idx, c in enumerate(data.get("comments") or []):
            results.append(
                RemoteComment(
                    comment_id=str(c.get("id") or f"c-{idx}"),
                    author=str((c.get("author") or {}).get("login", "unknown")),
                    body=str(c.get("body", "")),
                    created_at=str(c.get("createdAt", "")),
                )
            )
        return results


class InMemoryMockTransport(CloudReviewTransport):
    """Deterministic in-memory GitHub PR transport for Agy tests (supports crash simulation)."""

    def __init__(self) -> None:
        self.prs: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[RemoteComment]] = {}
        self._pr_seq = 0
        self._comment_seq = 0
        self.fail_after_create_pr_once = False
        self.fail_after_post_comment_once = False

    def find_pr_by_idem_key(self, idem_key: str) -> str | None:
        for pr_id, pr in self.prs.items():
            if extract_idem_marker(pr["body"]) == idem_key:
                return pr_id
        return None

    def create_pr(
        self, title: str, body: str, head_branch: str, base_branch: str, labels: list[str]
    ) -> str:
        self._pr_seq += 1
        pr_id = str(self._pr_seq)
        self.prs[pr_id] = {
            "title": title,
            "body": body,
            "head": head_branch,
            "base": base_branch,
            "labels": list(labels),
        }
        self.comments.setdefault(pr_id, [])
        if self.fail_after_create_pr_once:
            self.fail_after_create_pr_once = False
            raise TransientExternalError("Simulated crash right after remote PR creation")
        return pr_id

    def find_comment_by_idem_key(self, pr_id: str, idem_key: str) -> str | None:
        for c in self.comments.get(pr_id, []):
            if extract_idem_marker(c.body) == idem_key:
                return c.comment_id
        return None

    def post_comment(self, pr_id: str, body: str) -> str:
        self._comment_seq += 1
        cid = f"rc-{self._comment_seq}"
        self.comments.setdefault(pr_id, []).append(
            RemoteComment(
                comment_id=cid,
                author="swarm-orchestrator",
                body=body,
                created_at=utc_now_iso(),
            )
        )
        if self.fail_after_post_comment_once:
            self.fail_after_post_comment_once = False
            raise TransientExternalError("Simulated crash right after remote comment post")
        return cid

    def inject_reviewer_comment(self, pr_id: str, author: str, body: str) -> str:
        self._comment_seq += 1
        cid = f"rev-{self._comment_seq}"
        self.comments.setdefault(pr_id, []).append(
            RemoteComment(
                comment_id=cid,
                author=author,
                body=body,
                created_at=utc_now_iso(),
            )
        )
        return cid

    def list_comments(self, pr_id: str) -> list[RemoteComment]:
        return list(self.comments.get(pr_id, []))


class CloudReviewClient:
    """High-level Gate 2 review client combining idempotency and strict patch SHA-256 binding."""

    def __init__(
        self,
        db: SwarmDB,
        transport: CloudReviewTransport,
        ledger_repo_dir: Path,
        *,
        review_label: str = "swarm-review-requested",
    ) -> None:
        self.db = db
        self.transport = transport
        self.ledger_repo_dir = Path(ledger_repo_dir)
        self.review_label = review_label
        self.idem = IdempotentOpExecutor(db)

    def ensure_review_pr(
        self,
        *,
        run_id: str,
        task_id: str,
        candidate: CandidateRecord,
        spec_summary: str,
        head_branch: str,
        base_branch: str = "main",
    ) -> str:
        """Idempotently create an anonymized review PR for a run (zero leakage of original PR info)."""
        target_ref = f"pr:{run_id}"
        title = f"[Swarm-P1] {task_id} ({run_id})"

        def _create(idem_key: str) -> str:
            body = embed_idem_marker(
                (
                    f"## Isolated Verification Review Request\n\n"
                    f"- **Run ID**: `{run_id}`\n"
                    f"- **Task ID**: `{task_id}`\n"
                    f"- **Initial Candidate**: `{candidate.candidate_id}`\n"
                    f"- **Target Patch SHA-256**: `{candidate.patch_sha256}`\n\n"
                    f"### Task Specification\n\n{spec_summary}\n"
                ),
                idem_key,
            )
            return self.transport.create_pr(
                title=title,
                body=body,
                head_branch=head_branch,
                base_branch=base_branch,
                labels=[self.review_label],
            )

        res = self.idem.execute(
            run_id=run_id,
            logical_op_type="CREATE_PR",
            target_ref=target_ref,
            remote_lookup=self.transport.find_pr_by_idem_key,
            remote_create=_create,
        )
        return res.remote_id

    def post_review_request(
        self,
        *,
        run_id: str,
        pr_id: str,
        candidate: CandidateRecord,
        patch_text: str,
        reason: str = "initial_review",
    ) -> str:
        """Idempotently post a review request specifying exact candidate_id and patch_sha256."""
        target_ref = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:{reason}"

        def _create(idem_key: str) -> str:
            body = embed_idem_marker(
                (
                    f"### Cloud Review Request ({reason})\n\n"
                    f"Please review the candidate patch below and reply with a fenced `yaml` block "
                    f"conforming to `schema_version: \"v1\"`.\n\n"
                    f"- `target_candidate_id`: `{candidate.candidate_id}`\n"
                    f"- `target_patch_sha256`: `{candidate.patch_sha256}`\n\n"
                    f"```diff\n{patch_text}\n```\n"
                ),
                idem_key,
            )
            return self.transport.post_comment(pr_id, body)

        res = self.idem.execute(
            run_id=run_id,
            logical_op_type="POST_REVIEW_REQUEST",
            target_ref=target_ref,
            remote_lookup=lambda k: self.transport.find_comment_by_idem_key(pr_id, k),
            remote_create=_create,
        )
        return res.remote_id

    def post_format_repair_request(
        self,
        *,
        run_id: str,
        pr_id: str,
        candidate: CandidateRecord,
        attempt_no: int,
        error_detail: str,
    ) -> str:
        target_ref = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:repair-{attempt_no}"

        def _create(idem_key: str) -> str:
            body = embed_idem_marker(
                (
                    f"### Review Format Repair Request (#{attempt_no})\n\n"
                    f"Previous review comment could not be parsed (`{error_detail}`).\n"
                    f"Please reply with valid `schema_version: \"v1\"` YAML including:\n"
                    f"- `target_candidate_id: \"{candidate.candidate_id}\"`\n"
                    f"- `target_patch_sha256: \"{candidate.patch_sha256}\"`\n"
                    f"- `decision`: `APPROVE` | `REQUEST_CHANGES` | `REFUTE_HYPOTHESIS`\n"
                ),
                idem_key,
            )
            return self.transport.post_comment(pr_id, body)

        res = self.idem.execute(
            run_id=run_id,
            logical_op_type="POST_FORMAT_REPAIR",
            target_ref=target_ref,
            remote_lookup=lambda k: self.transport.find_comment_by_idem_key(pr_id, k),
            remote_create=_create,
        )
        return res.remote_id

    def evaluate_review_comment(
        self,
        *,
        run_id: str,
        candidate: CandidateRecord,
        comment: RemoteComment,
        wait_time_sec: float = 0.0,
    ) -> ReviewEvaluationOutcome:
        """Parse a reviewer comment, enforce strict patch_sha256 binding, and record in SQLite."""
        try:
            parsed = parse_structured_review_yaml(comment.body)
        except ReviewFormatError as exc:
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.ERROR,
                is_hash_valid=False,
                format_error=str(exc),
                feedback_summary=f"Malformed reviewer YAML: {exc}",
            )

        review_id = f"rev-{uuid.uuid4().hex[:12]}"
        reviews_dir = self.ledger_repo_dir / "reviews"
        reviews_dir.mkdir(parents=True, exist_ok=True)
        raw_rel = f"reviews/{review_id}.md"
        (self.ledger_repo_dir / raw_rel).write_text(comment.body, encoding="utf-8")

        # Strict patch SHA-256 verification (DESIGN.md 6.2 & AT-11)
        is_hash_valid = (
            parsed.target_patch_sha256 == candidate.patch_sha256.lower()
        )

        record = CloudReviewRecord(
            review_id=review_id,
            run_id=run_id,
            candidate_id=candidate.candidate_id,
            reviewed_patch_sha256=parsed.target_patch_sha256,
            reviewer_model_id=parsed.reviewer_model_id,
            decision=parsed.decision,
            confidence=parsed.confidence,
            remote_comment_id=comment.comment_id,
            raw_review_path=raw_rel,
            wait_time_sec=round(wait_time_sec, 4),
            is_hash_valid=1 if is_hash_valid else 0,
            created_at=utc_now_iso(),
        )
        self.db.insert_cloud_review(record)

        if not is_hash_valid:
            # Unconditionally invalidate stale approval/review and demand re-review
            self.db.update_candidate_disposition(
                candidate.candidate_id,
                gate2_decision=Gate2Decision.STALE_HASH.value,
                rejection_reason=(
                    f"STALE_HASH: reviewed {parsed.target_patch_sha256[:12]} "
                    f"!= current {candidate.patch_sha256[:12]}"
                ),
            )
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.STALE_HASH,
                is_hash_valid=False,
                review_record=record,
                parsed_review=parsed,
                requires_rereview=True,
                feedback_summary=(
                    f"Stale patch hash ({parsed.target_patch_sha256[:12]}); "
                    f"re-review required for {candidate.patch_sha256[:12]}"
                ),
            )

        # Map cloud_reviews.decision -> candidates.gate2_decision (SR-02)
        if parsed.decision == "APPROVE":
            g2 = Gate2Decision.APPROVED
        elif parsed.decision == "REQUEST_CHANGES":
            g2 = Gate2Decision.REQUEST_CHANGES
        else:
            g2 = Gate2Decision.REFUTE_HYPOTHESIS

        findings_text = "; ".join(
            f"[{f.get('severity', 'info')}] {f.get('file', '')}:{f.get('line', '')} "
            f"{f.get('description', '')}"
            for f in parsed.findings
        )
        evidence_ref = raw_rel if g2 == Gate2Decision.REFUTE_HYPOTHESIS else None
        self.db.update_candidate_disposition(
            candidate.candidate_id,
            gate2_decision=g2.value,
        )
        return ReviewEvaluationOutcome(
            gate2_decision=g2,
            is_hash_valid=True,
            review_record=record,
            parsed_review=parsed,
            requires_rereview=False,
            feedback_summary=findings_text or parsed.decision,
            evidence_ref=evidence_ref,
        )
