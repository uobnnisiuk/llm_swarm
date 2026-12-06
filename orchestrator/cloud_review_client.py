"""Async Cloud AI Review client over isolated Private GitHub PRs with strict patch SHA-256 binding.

Reference: DESIGN.md Section 6.2, IMPLEMENTATION_PLAN.md Step 3, ACCEPTANCE_TESTS.md AT-11, AT-12.
No paid API keys assumed; GitHub PR/comment async bus is the default transport.
"""

from __future__ import annotations

import abc
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from orchestrator.config import assert_not_production_repo
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.idempotency import (
    FatalExternalError,
    IdempotentOpExecutor,
    TransientExternalError,
    compute_idem_key,
    embed_idem_marker,
    extract_idem_marker,
)
from orchestrator.models import (
    CandidateRecord,
    CloudReviewRecord,
    ExternalOpStatus,
    Gate2Decision,
)

YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
STRICT_FIELD_FORBIDDEN_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
REVIEW_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{24}$")
VALID_REVIEW_DECISIONS = frozenset({"APPROVE", "REQUEST_CHANGES", "REFUTE_HYPOTHESIS"})
VALID_CONFIDENCES = frozenset({"high", "medium", "low"})
VALID_FINDING_SEVERITIES = frozenset({"critical", "major", "minor", "info"})
DEFAULT_REVIEWER_ALLOWLIST_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "reviewer_allowlist.yaml"
)


class ReviewFormatError(ValueError):
    """Raised when a cloud reviewer comment cannot be parsed into schema v1 YAML."""


class _StrictYAMLReviewLoader(yaml.SafeLoader):
    """SafeLoader subclass that rejects duplicate mapping keys."""


def _construct_mapping_no_duplicates(
    loader: _StrictYAMLReviewLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            already_present = key in mapping
        except TypeError as exc:
            raise ReviewFormatError(f"Unhashable YAML mapping key: {key!r}") from exc
        if already_present:
            raise ReviewFormatError(f"Duplicate YAML key: {key!r}")
        value = loader.construct_object(value_node, deep=deep)
        mapping[key] = value
    return mapping


_StrictYAMLReviewLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_duplicates,
)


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
    review_request_id: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    token_usage_available: bool = False
    evidence: Any = None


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
    is_authorized: bool = True
    is_model_mismatch: bool = False


def _has_forbidden_strict_chars(value: str) -> bool:
    if STRICT_FIELD_FORBIDDEN_RE.search(value):
        return True
    return any(unicodedata.category(ch).startswith("C") for ch in value)


def _validate_strict_token_field(field_name: str, value: Any) -> str:
    """Reject non-string, empty, or whitespace/tab/newline/control-char tainted fields (SR-05)."""
    if not isinstance(value, str):
        raise ReviewFormatError(f"Field {field_name!r} must be a string")
    if not value:
        raise ReviewFormatError(f"Field {field_name!r} must not be empty")
    if _has_forbidden_strict_chars(value):
        raise ReviewFormatError(
            f"Field {field_name!r} contains forbidden whitespace or control characters: {value!r}"
        )
    return value


def _is_valid_evidence_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    return not any(
        unicodedata.category(ch).startswith("C") and ch not in ("\n", "\r", "\t")
        for ch in value
    )


def _is_valid_evidence_mapping(value: Any) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    has_nonempty_val = False
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip():
            return False
        if _is_valid_evidence_text(v):
            has_nonempty_val = True
        elif isinstance(v, list) and v and all(_is_valid_evidence_text(x) for x in v):
            has_nonempty_val = True
        elif isinstance(v, dict) and _is_valid_evidence_mapping(v):
            has_nonempty_val = True
        elif v is None or v == "" or v == [] or v == {}:
            continue
        else:
            return False
    return has_nonempty_val


def _validate_refute_evidence(data: dict[str, Any], findings: list[dict[str, Any]]) -> Any:
    """Validate structural presence of evidence for REFUTE_HYPOTHESIS (CG-04)."""
    if "evidence" in data:
        ev = data["evidence"]
        if _is_valid_evidence_text(ev):
            return ev
        if isinstance(ev, list) and len(ev) > 0:
            if all(
                _is_valid_evidence_text(item) or _is_valid_evidence_mapping(item)
                for item in ev
            ):
                return ev
            raise ReviewFormatError(
                "REFUTE_HYPOTHESIS 'evidence' list contains empty or structurally invalid items"
            )
        if _is_valid_evidence_mapping(ev):
            return ev
        raise ReviewFormatError(
            "REFUTE_HYPOTHESIS requires non-empty structurally valid 'evidence'"
        )

    finding_evidence = [
        f["counterexample_or_evidence"]
        for f in findings
        if _is_valid_evidence_text(f.get("counterexample_or_evidence"))
    ]
    if finding_evidence:
        return finding_evidence

    raise ReviewFormatError(
        "REFUTE_HYPOTHESIS requires non-empty 'evidence' field"
    )


def load_reviewer_allowlist(path: Path) -> dict[str, str]:
    """Load authorized Gate 2 reviewer login -> model_id mapping from YAML (CG-04)."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in reviewer allowlist: {path}")
    reviewers = raw.get("reviewers")
    if reviewers is None:
        return {}
    if not isinstance(reviewers, dict):
        raise ValueError(f"'reviewers' must be a mapping in reviewer allowlist: {path}")
    allowlist: dict[str, str] = {}
    for login, model_id in reviewers.items():
        if not isinstance(login, str) or not login or _has_forbidden_strict_chars(login):
            raise ValueError(f"Invalid reviewer login in {path}: {login!r}")
        if not isinstance(model_id, str) or not model_id or _has_forbidden_strict_chars(model_id):
            raise ValueError(f"Invalid reviewer model_id for {login!r} in {path}: {model_id!r}")
        allowlist[login] = model_id
    return allowlist


def _validate_optional_nonneg_int(field_name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReviewFormatError(
            f"'token_usage.{field_name}' must be a non-negative integer, "
            f"got {type(value).__name__}: {value!r}"
        )
    if value < 0:
        raise ReviewFormatError(
            f"'token_usage.{field_name}' must be >= 0, got {value!r}"
        )
    return value


def parse_structured_review_yaml(comment_body: str) -> ParsedCloudReview:
    """Parse and validate a schema v1 YAML review block per DESIGN.md Section 6.2."""
    matches = YAML_FENCE_RE.findall(comment_body or "")
    if len(matches) > 1:
        raise ReviewFormatError(
            f"Ambiguous review comment: found {len(matches)} YAML fences, expected at most 1"
        )
    yaml_text = matches[0] if len(matches) == 1 else (comment_body or "").strip()
    if not yaml_text:
        raise ReviewFormatError("Empty review comment body")
    try:
        data = yaml.load(yaml_text, Loader=_StrictYAMLReviewLoader)
    except yaml.YAMLError as exc:
        raise ReviewFormatError(f"YAML syntax error: {exc}") from exc
    if not isinstance(data, dict):
        raise ReviewFormatError("Review YAML must be a mapping")

    required = (
        "schema_version",
        "target_candidate_id",
        "target_patch_sha256",
        "reviewer_model_id",
        "review_request_id",
        "decision",
        "confidence",
    )
    missing = [k for k in required if k not in data or data[k] is None or data[k] == ""]
    if missing:
        raise ReviewFormatError(f"Missing required review fields: {missing}")

    schema_version = _validate_strict_token_field("schema_version", data["schema_version"])
    if schema_version != "v1":
        raise ReviewFormatError(f"Unsupported schema_version: {schema_version!r}")

    target_candidate_id = _validate_strict_token_field(
        "target_candidate_id", data["target_candidate_id"]
    )
    target_patch_sha256 = _validate_strict_token_field(
        "target_patch_sha256", data["target_patch_sha256"]
    ).lower()
    reviewer_model_id = _validate_strict_token_field(
        "reviewer_model_id", data["reviewer_model_id"]
    )
    review_request_id = _validate_strict_token_field(
        "review_request_id", data["review_request_id"]
    ).lower()
    if not REVIEW_REQUEST_ID_RE.fullmatch(review_request_id):
        raise ReviewFormatError(
            f"Field 'review_request_id' must be a 24-character hex token, got {review_request_id!r}"
        )

    decision = _validate_strict_token_field("decision", data["decision"])
    if decision not in VALID_REVIEW_DECISIONS:
        raise ReviewFormatError(f"Invalid decision: {decision!r}")

    confidence = _validate_strict_token_field("confidence", data["confidence"]).lower()
    if confidence not in VALID_CONFIDENCES:
        raise ReviewFormatError(f"Invalid confidence: {confidence!r}")

    findings = data.get("findings")
    if findings is None:
        findings = []
    if not isinstance(findings, list):
        raise ReviewFormatError("'findings' must be a list")
    parsed_findings: list[dict[str, Any]] = []
    for item in findings:
        if not isinstance(item, dict):
            raise ReviewFormatError("'findings' items must be mappings")
        sev = _validate_strict_token_field("findings[].severity", item.get("severity")).lower()
        if sev not in VALID_FINDING_SEVERITIES:
            raise ReviewFormatError(f"Invalid finding severity: {sev!r}")
        desc = item.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise ReviewFormatError("Each finding must have a non-empty string 'description'")
        if "counterexample_or_evidence" in item and item["counterexample_or_evidence"] is not None:
            ce = item["counterexample_or_evidence"]
            if not isinstance(ce, str) or not ce.strip():
                raise ReviewFormatError(
                    "Finding 'counterexample_or_evidence' must be a non-empty string when present"
                )
        normalized_item = dict(item)
        normalized_item["severity"] = sev
        parsed_findings.append(normalized_item)

    if decision == "APPROVE":
        blocking = [
            f["severity"]
            for f in parsed_findings
            if f["severity"] in ("critical", "major")
        ]
        if blocking:
            raise ReviewFormatError(
                f"Contradictory review: decision 'APPROVE' cannot include "
                f"critical/major findings ({blocking})"
            )

    unresolved = data.get("unresolved_questions")
    if unresolved is None:
        unresolved = []
    if not isinstance(unresolved, list):
        raise ReviewFormatError("'unresolved_questions' must be a list")

    usage = data.get("token_usage")
    if usage is not None and not isinstance(usage, dict):
        raise ReviewFormatError("'token_usage' must be a mapping")
    usage = usage or {}
    prompt_tokens = _validate_optional_nonneg_int("prompt_tokens", usage.get("prompt_tokens"))
    completion_tokens = _validate_optional_nonneg_int(
        "completion_tokens", usage.get("completion_tokens")
    )
    token_avail = (prompt_tokens is not None) or (completion_tokens is not None)

    evidence: Any = data.get("evidence")
    if decision == "REFUTE_HYPOTHESIS":
        evidence = _validate_refute_evidence(data, parsed_findings)

    return ParsedCloudReview(
        schema_version="v1",
        target_candidate_id=target_candidate_id,
        target_patch_sha256=target_patch_sha256,
        reviewer_model_id=reviewer_model_id,
        decision=decision,
        confidence=confidence,
        review_request_id=review_request_id,
        findings=parsed_findings,
        unresolved_questions=[str(q) for q in unresolved],
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        token_usage_available=token_avail,
        evidence=evidence,
    )


@dataclass(frozen=True)
class PublishedBranchInfo:
    head_branch: str
    base_branch: str
    base_commit_sha: str
    head_commit_sha: str
    pr_diff_sha256: str
    sent_patch_sha256: str
    is_update: bool = False


def format_branch_lineage_remote_id(info: PublishedBranchInfo) -> str:
    """Encode commit and patch SHA lineage into external_ops.remote_id for audit cross-checking."""
    return (
        f"{info.head_commit_sha}"
        f"|base={info.base_commit_sha}"
        f"|pr_diff_sha256={info.pr_diff_sha256}"
        f"|sent_patch_sha256={info.sent_patch_sha256}"
    )


def parse_branch_lineage_remote_id(remote_id: str) -> dict[str, str]:
    """Parse lineage metadata encoded by format_branch_lineage_remote_id."""
    parts = (remote_id or "").split("|")
    parsed: dict[str, str] = {}
    if parts and parts[0]:
        parsed["head_commit_sha"] = parts[0]
    for part in parts[1:]:
        if "=" in part:
            k, v = part.split("=", 1)
            parsed[k.strip()] = v.strip()
    return parsed


class CloudReviewTransport(abc.ABC):
    """Transport abstraction for isolated Private GitHub PR communication."""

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
        """Create/update base and head branches for a candidate commit and return lineage info."""
        sent_sha = candidate.patch_sha256.lower()
        pr_diff_sha = (
            hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
            if patch_text is not None
            else sent_sha
        )
        base_sha = hashlib.sha256(f"base:{run_id}:{task_id}".encode("utf-8")).hexdigest()[:40]
        head_sha = hashlib.sha256(
            f"head:{run_id}:{candidate.candidate_id}:{sent_sha}".encode("utf-8")
        ).hexdigest()[:40]
        return PublishedBranchInfo(
            head_branch=head_branch,
            base_branch=base_branch,
            base_commit_sha=base_sha,
            head_commit_sha=head_sha,
            pr_diff_sha256=pr_diff_sha,
            sent_patch_sha256=sent_sha,
            is_update=is_update,
        )

    def update_pr(
        self, pr_id: str, *, title: str | None = None, body: str | None = None
    ) -> None:
        """Update an existing PR's metadata without creating a new PR."""
        return None

    def get_pr_head_sha(self, pr_id: str) -> str | None:
        """Return the current head commit SHA of the PR if available."""
        return None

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

    def __init__(
        self,
        isolated_repo: str,
        *,
        remote_url: str | None = None,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        if not isolated_repo:
            raise ValueError("isolated_repo must be configured for GitHubCLITransport")
        assert_not_production_repo(isolated_repo)
        resolved_remote = remote_url or f"https://github.com/{isolated_repo}.git"
        assert_not_production_repo(resolved_remote)
        self.isolated_repo = isolated_repo
        self.remote_url = resolved_remote
        self._run_cmd = command_runner or subprocess.run

    def _gh(self, *args: str) -> str:
        res = self._run_cmd(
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

    def _git(
        self,
        cwd: Path,
        *args: str,
        input_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        res = self._run_cmd(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=False,
            input=input_text,
            env=env,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            low = err.lower()
            if (
                "authentication" in low
                or "permission denied" in low
                or "401" in low
                or "403" in low
            ):
                raise FatalExternalError(f"git auth/permission error: {err}")
            raise TransientExternalError(f"git command failed ({res.returncode}): {err}")
        return res.stdout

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
        """Build deterministic base & candidate commits, verify patch SHA, and push to isolated repo."""
        assert_not_production_repo(self.isolated_repo)
        assert_not_production_repo(self.remote_url)
        if snapshot_tar is None or not Path(snapshot_tar).is_file():
            raise FatalExternalError(
                f"snapshot_tar is required to publish candidate branch on GitHubCLITransport: {snapshot_tar!r}"
            )

        sent_patch_sha256 = candidate.patch_sha256.lower()
        effective_patch = patch_text or ""

        with tempfile.TemporaryDirectory(prefix="swarm_pr_stage_") as tmpdir:
            stage = Path(tmpdir) / "repo"
            stage.mkdir(parents=True, exist_ok=True)
            with tarfile.open(snapshot_tar, "r:*") as tf:
                for member in tf.getmembers():
                    member_path = Path(member.name)
                    if member_path.is_absolute() or ".." in member_path.parts:
                        raise FatalExternalError(f"Unsafe tar member path: {member.name!r}")
                tf.extractall(path=stage, filter="data")

            if (stage / ".git").exists():
                raise FatalExternalError("Snapshot tarball unexpectedly contained .git directory")

            base_env = dict(os.environ)
            base_env["GIT_AUTHOR_NAME"] = "swarm-snapshot"
            base_env["GIT_AUTHOR_EMAIL"] = "swarm-snapshot@localhost"
            base_env["GIT_COMMITTER_NAME"] = "swarm-snapshot"
            base_env["GIT_COMMITTER_EMAIL"] = "swarm-snapshot@localhost"
            base_env["GIT_AUTHOR_DATE"] = "2026-01-01T00:00:00Z"
            base_env["GIT_COMMITTER_DATE"] = "2026-01-01T00:00:00Z"

            self._git(stage, "init", "-b", base_branch)
            self._git(stage, "config", "user.name", "swarm-snapshot")
            self._git(stage, "config", "user.email", "swarm-snapshot@localhost")
            self._git(stage, "add", "-A")
            self._git(
                stage,
                "commit",
                "-m",
                f"chore: isolated task base snapshot ({task_id})",
                env=base_env,
            )
            base_commit_sha = self._git(stage, "rev-parse", "HEAD").strip()

            self._git(stage, "checkout", "-b", head_branch)
            if effective_patch:
                self._git(
                    stage,
                    "apply",
                    "--whitespace=nowarn",
                    "-",
                    input_text=effective_patch,
                )
                self._git(stage, "add", "-A")
                self._git(
                    stage,
                    "commit",
                    "-m",
                    f"swarm({run_id}): {candidate.candidate_id} patch {sent_patch_sha256[:12]}",
                )
            else:
                self._git(
                    stage,
                    "commit",
                    "--allow-empty",
                    "-m",
                    f"swarm({run_id}): {candidate.candidate_id} empty patch",
                )
            head_commit_sha = self._git(stage, "rev-parse", "HEAD").strip()

            pr_diff_text = self._git(stage, "diff", base_commit_sha, head_commit_sha)
            pr_diff_sha256 = hashlib.sha256(pr_diff_text.encode("utf-8")).hexdigest()
            if pr_diff_sha256 != sent_patch_sha256:
                raise FatalExternalError(
                    f"PR diff SHA-256 ({pr_diff_sha256}) does not match "
                    f"candidate patch SHA-256 ({sent_patch_sha256})"
                )

            push_prefix = (
                ["-c", "credential.helper=!gh auth git-credential"]
                if self.remote_url.startswith(("http://", "https://"))
                else []
            )
            self._git(
                stage,
                *push_prefix,
                "push",
                self.remote_url,
                f"refs/heads/{base_branch}:refs/heads/{base_branch}",
            )
            self._git(
                stage,
                *push_prefix,
                "push",
                "--force",
                self.remote_url,
                f"refs/heads/{head_branch}:refs/heads/{head_branch}",
            )

        return PublishedBranchInfo(
            head_branch=head_branch,
            base_branch=base_branch,
            base_commit_sha=base_commit_sha,
            head_commit_sha=head_commit_sha,
            pr_diff_sha256=pr_diff_sha256,
            sent_patch_sha256=sent_patch_sha256,
            is_update=is_update,
        )

    def update_pr(
        self, pr_id: str, *, title: str | None = None, body: str | None = None
    ) -> None:
        args = ["pr", "edit", str(pr_id)]
        if title is not None:
            args.extend(["--title", title])
        if body is not None:
            args.extend(["--body", body])
        if len(args) > 3:
            self._gh(*args)

    def get_pr_head_sha(self, pr_id: str) -> str | None:
        out = self._gh("pr", "view", str(pr_id), "--json", "headRefOid")
        data = json.loads(out)
        oid = data.get("headRefOid")
        return str(oid) if oid else None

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
        self.branches: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[RemoteComment]] = {}
        self._pr_seq = 0
        self._comment_seq = 0
        self.fail_after_create_pr_once = False
        self.fail_after_post_comment_once = False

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
        info = super().publish_candidate_branch(
            run_id=run_id,
            task_id=task_id,
            candidate=candidate,
            head_branch=head_branch,
            base_branch=base_branch,
            snapshot_tar=snapshot_tar,
            patch_text=patch_text,
            is_update=is_update,
        )
        self.branches[base_branch] = {"commit_sha": info.base_commit_sha}
        self.branches[head_branch] = {
            "commit_sha": info.head_commit_sha,
            "base_commit_sha": info.base_commit_sha,
            "pr_diff_sha256": info.pr_diff_sha256,
            "candidate_id": candidate.candidate_id,
        }
        for pr in self.prs.values():
            if pr.get("head") == head_branch:
                pr["head_commit_sha"] = info.head_commit_sha
                pr["base_commit_sha"] = info.base_commit_sha
                pr["pr_diff_sha256"] = info.pr_diff_sha256
        return info

    def update_pr(
        self, pr_id: str, *, title: str | None = None, body: str | None = None
    ) -> None:
        pr = self.prs.get(pr_id)
        if pr is None:
            return
        if title is not None:
            pr["title"] = title
        if body is not None:
            pr["body"] = body
        pr["update_count"] = int(pr.get("update_count", 0)) + 1

    def get_pr_head_sha(self, pr_id: str) -> str | None:
        pr = self.prs.get(pr_id)
        if pr is None:
            return None
        val = pr.get("head_commit_sha")
        return str(val) if val else None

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
        head_info = self.branches.get(head_branch, {})
        self.prs[pr_id] = {
            "title": title,
            "body": body,
            "head": head_branch,
            "base": base_branch,
            "labels": list(labels),
            "head_commit_sha": head_info.get("commit_sha"),
            "base_commit_sha": head_info.get("base_commit_sha"),
            "pr_diff_sha256": head_info.get("pr_diff_sha256"),
            "update_count": 0,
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
        reviewer_allowlist: dict[str, str] | None = None,
        reviewer_allowlist_path: Path | None = None,
    ) -> None:
        self.db = db
        self.transport = transport
        self.ledger_repo_dir = Path(ledger_repo_dir)
        self.review_label = review_label
        self.idem = IdempotentOpExecutor(db)
        self._published_branches: dict[tuple[str, str], PublishedBranchInfo] = {}
        if reviewer_allowlist is not None:
            self.reviewer_allowlist: dict[str, str] = dict(reviewer_allowlist)
        elif reviewer_allowlist_path is not None:
            self.reviewer_allowlist = load_reviewer_allowlist(Path(reviewer_allowlist_path))
        elif DEFAULT_REVIEWER_ALLOWLIST_PATH.exists():
            self.reviewer_allowlist = load_reviewer_allowlist(DEFAULT_REVIEWER_ALLOWLIST_PATH)
        else:
            self.reviewer_allowlist = {}

    def is_authorized_reviewer(self, author: str) -> bool:
        return author in self.reviewer_allowlist

    def latest_review_request_id(
        self, run_id: str, candidate_id: str, patch_sha256: str
    ) -> str | None:
        """Return the latest COMMITTED POST_REVIEW_REQUEST / POST_FORMAT_REPAIR idem_key for candidate_id and patch_sha256."""
        prefix = f"{candidate_id}:{patch_sha256[:12].lower()}:"
        rows = self.db._conn.execute(
            """
            SELECT idem_key, target_ref
            FROM external_ops
            WHERE run_id = ?
              AND status = 'COMMITTED'
              AND logical_op_type IN ('POST_REVIEW_REQUEST', 'POST_FORMAT_REPAIR')
            ORDER BY created_at DESC, rowid DESC
            """,
            (run_id,),
        ).fetchall()
        for row in rows:
            if str(row["target_ref"]).startswith(prefix):
                return str(row["idem_key"])
        return None

    def _format_expected_reviewer_model_ids(self) -> str:
        if not self.reviewer_allowlist:
            return ""
        pairs = ", ".join(
            f"`{login}` -> `{model_id}`"
            for login, model_id in self.reviewer_allowlist.items()
        )
        return f"- Expected `reviewer_model_id` by reviewer login: {pairs}\n"

    def get_published_branch_info(
        self, run_id: str, candidate_id: str
    ) -> PublishedBranchInfo | None:
        cached = self._published_branches.get((run_id, candidate_id))
        if cached is not None:
            return cached
        rows = self.db._conn.execute(
            """
            SELECT target_ref, remote_id
            FROM external_ops
            WHERE run_id = ? AND logical_op_type = 'SYNC_PR_HEAD' AND status = 'COMMITTED'
            ORDER BY created_at DESC
            """,
            (run_id,),
        ).fetchall()
        for row in rows:
            target_ref = str(row["target_ref"])
            remote_id = str(row["remote_id"] or "")
            parts = target_ref.split(":", 2)
            if len(parts) == 3 and parts[1] == candidate_id:
                parsed = parse_branch_lineage_remote_id(remote_id)
                if parsed.get("head_commit_sha") and parsed.get("pr_diff_sha256"):
                    info = PublishedBranchInfo(
                        head_branch=parts[0],
                        base_branch=f"swarm/base/{run_id}",
                        base_commit_sha=parsed.get("base", ""),
                        head_commit_sha=parsed["head_commit_sha"],
                        pr_diff_sha256=parsed["pr_diff_sha256"],
                        sent_patch_sha256=parsed.get("sent_patch_sha256", parts[2]),
                    )
                    self._published_branches[(run_id, candidate_id)] = info
                    return info
        return None

    def sync_candidate_branch(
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
    ) -> tuple[PublishedBranchInfo, bool]:
        """Idempotently publish/update the candidate branch and record SHA lineage in external_ops."""
        target_ref = f"{head_branch}:{candidate.candidate_id}:{candidate.patch_sha256.lower()}"
        published_holder: list[PublishedBranchInfo] = []

        def _publish(_idem_key: str) -> str:
            info = self.transport.publish_candidate_branch(
                run_id=run_id,
                task_id=task_id,
                candidate=candidate,
                head_branch=head_branch,
                base_branch=base_branch,
                snapshot_tar=snapshot_tar,
                patch_text=patch_text,
                is_update=is_update,
            )
            if info.pr_diff_sha256.lower() != candidate.patch_sha256.lower():
                raise FatalExternalError(
                    f"PR diff SHA-256 ({info.pr_diff_sha256}) != candidate patch SHA-256 "
                    f"({candidate.patch_sha256})"
                )
            published_holder.append(info)
            return format_branch_lineage_remote_id(info)

        res = self.idem.execute(
            run_id=run_id,
            logical_op_type="SYNC_PR_HEAD",
            target_ref=target_ref,
            remote_lookup=lambda _k: None,
            remote_create=_publish,
        )
        if published_holder:
            info = published_holder[0]
        else:
            parsed = parse_branch_lineage_remote_id(res.remote_id)
            info = PublishedBranchInfo(
                head_branch=head_branch,
                base_branch=base_branch,
                base_commit_sha=parsed.get("base", ""),
                head_commit_sha=parsed.get("head_commit_sha", ""),
                pr_diff_sha256=parsed.get("pr_diff_sha256", candidate.patch_sha256.lower()),
                sent_patch_sha256=parsed.get("sent_patch_sha256", candidate.patch_sha256.lower()),
                is_update=is_update,
            )
        self._published_branches[(run_id, candidate.candidate_id)] = info
        return info, res.already_committed

    def _build_pr_body(
        self,
        *,
        run_id: str,
        task_id: str,
        candidate: CandidateRecord,
        spec_summary: str,
        idem_key: str,
        branch_info: PublishedBranchInfo | None = None,
    ) -> str:
        commit_section = ""
        if branch_info is not None:
            commit_section = (
                f"- **Base Branch**: `{branch_info.base_branch}` (`{branch_info.base_commit_sha}`)\n"
                f"- **Head Branch**: `{branch_info.head_branch}` (`{branch_info.head_commit_sha}`)\n"
                f"- **PR Diff SHA-256**: `{branch_info.pr_diff_sha256}`\n"
            )
        return embed_idem_marker(
            (
                f"## Isolated Verification Review Request\n\n"
                f"- **Run ID**: `{run_id}`\n"
                f"- **Task ID**: `{task_id}`\n"
                f"- **Current Candidate**: `{candidate.candidate_id}`\n"
                f"- **Target Patch SHA-256**: `{candidate.patch_sha256}`\n"
                f"{commit_section}\n"
                f"### Task Specification\n\n{spec_summary}\n"
            ),
            idem_key,
        )

    def ensure_review_pr(
        self,
        *,
        run_id: str,
        task_id: str,
        candidate: CandidateRecord,
        spec_summary: str,
        head_branch: str,
        base_branch: str = "main",
        snapshot_tar: Path | None = None,
        patch_text: str | None = None,
    ) -> str:
        """Idempotently create or update an anonymized review PR for a run (zero leakage)."""
        target_ref = f"pr:{run_id}"
        title = f"[Swarm-P1] {task_id} ({run_id})"
        create_pr_idem_key = compute_idem_key(run_id, "CREATE_PR", target_ref)
        existing_pr_op = self.db.get_external_op(create_pr_idem_key)
        is_update = bool(
            existing_pr_op
            and existing_pr_op["status"] == ExternalOpStatus.COMMITTED.value
            and existing_pr_op.get("remote_id")
        )

        branch_info, sync_already_committed = self.sync_candidate_branch(
            run_id=run_id,
            task_id=task_id,
            candidate=candidate,
            head_branch=head_branch,
            base_branch=base_branch,
            snapshot_tar=snapshot_tar,
            patch_text=patch_text,
            is_update=is_update,
        )

        def _create(idem_key: str) -> str:
            body = self._build_pr_body(
                run_id=run_id,
                task_id=task_id,
                candidate=candidate,
                spec_summary=spec_summary,
                idem_key=idem_key,
                branch_info=branch_info,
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
        if res.already_committed and not sync_already_committed:
            updated_body = self._build_pr_body(
                run_id=run_id,
                task_id=task_id,
                candidate=candidate,
                spec_summary=spec_summary,
                idem_key=create_pr_idem_key,
                branch_info=branch_info,
            )
            self.transport.update_pr(res.remote_id, title=title, body=updated_body)
        return res.remote_id

    def post_review_request(
        self,
        *,
        run_id: str,
        pr_id: str,
        candidate: CandidateRecord,
        patch_text: str,
        reason: str = "initial_review",
        head_commit_sha: str | None = None,
        base_commit_sha: str | None = None,
        pr_diff_sha256: str | None = None,
    ) -> str:
        """Idempotently post a review request bound to exact candidate_id, commit SHA, and patch SHA-256."""
        target_ref = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:{reason}"
        branch_info = self.get_published_branch_info(run_id, candidate.candidate_id)
        eff_head_sha = head_commit_sha or (branch_info.head_commit_sha if branch_info else "")
        eff_base_sha = base_commit_sha or (branch_info.base_commit_sha if branch_info else "")
        eff_pr_diff_sha = (
            pr_diff_sha256
            or (branch_info.pr_diff_sha256 if branch_info else "")
        ).lower()
        expected_patch_sha = candidate.patch_sha256.lower()
        if eff_pr_diff_sha and eff_pr_diff_sha != expected_patch_sha:
            raise FatalExternalError(
                f"Cannot post review request: PR diff SHA-256 ({eff_pr_diff_sha}) != "
                f"candidate patch SHA-256 ({expected_patch_sha})"
            )

        commit_lines = ""
        if eff_head_sha:
            commit_lines += f"- `target_commit_sha`: `{eff_head_sha}`\n"
        if eff_base_sha:
            commit_lines += f"- `base_commit_sha`: `{eff_base_sha}`\n"
        if eff_pr_diff_sha:
            commit_lines += f"- `pr_diff_sha256`: `{eff_pr_diff_sha}`\n"

        expected_reviewer_line = self._format_expected_reviewer_model_ids()

        def _create(idem_key: str) -> str:
            body = embed_idem_marker(
                (
                    f"### Cloud Review Request ({reason})\n\n"
                    f"Please review the candidate patch below and reply with a fenced `yaml` block "
                    f"conforming to `schema_version: \"v1\"`.\n\n"
                    f"- `target_candidate_id`: `{candidate.candidate_id}`\n"
                    f"- `target_patch_sha256`: `{candidate.patch_sha256}`\n"
                    f"- `review_request_id`: `{idem_key}` (include this exact value as `review_request_id` in your reply YAML)\n"
                    f"{expected_reviewer_line}"
                    f"{commit_lines}\n"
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
        expected_reviewer_line = self._format_expected_reviewer_model_ids()

        def _create(idem_key: str) -> str:
            body = embed_idem_marker(
                (
                    f"### Review Format Repair Request (#{attempt_no})\n\n"
                    f"Previous review comment could not be parsed (`{error_detail}`).\n"
                    f"Please reply with valid `schema_version: \"v1\"` YAML including:\n"
                    f"- `target_candidate_id: \"{candidate.candidate_id}\"`\n"
                    f"- `target_patch_sha256: \"{candidate.patch_sha256}\"`\n"
                    f"- `review_request_id: \"{idem_key}\"` (include this exact value as `review_request_id` in your reply YAML)\n"
                    f"{expected_reviewer_line}"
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
        expected_review_request_id: str | None = None,
    ) -> ReviewEvaluationOutcome:
        """Parse a reviewer comment, enforce allowlist and strict candidate_id + patch_sha256 binding."""
        expected_model_id = self.reviewer_allowlist.get(comment.author)
        if expected_model_id is None:
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.ERROR,
                is_hash_valid=False,
                is_authorized=False,
                feedback_summary=f"Unauthorized reviewer login: {comment.author!r}",
            )

        existing_records = (
            [
                rev
                for rev in self.db.list_cloud_reviews(candidate.candidate_id)
                if rev.remote_comment_id == comment.comment_id
            ]
            if comment.comment_id
            else []
        )
        existing_record = existing_records[-1] if existing_records else None

        try:
            parsed = parse_structured_review_yaml(comment.body)
        except ReviewFormatError as exc:
            record: CloudReviewRecord | None = None
            if comment.comment_id:
                if existing_record is not None:
                    record = existing_record
                else:
                    review_id = f"rev-{uuid.uuid4().hex[:12]}"
                    reviews_dir = self.ledger_repo_dir / "reviews"
                    reviews_dir.mkdir(parents=True, exist_ok=True)
                    raw_rel = f"reviews/{review_id}.md"
                    (self.ledger_repo_dir / raw_rel).write_text(comment.body, encoding="utf-8")
                    record = CloudReviewRecord(
                        review_id=review_id,
                        run_id=run_id,
                        candidate_id=candidate.candidate_id,
                        reviewed_patch_sha256=candidate.patch_sha256,
                        reviewer_model_id=expected_model_id,
                        decision=Gate2Decision.ERROR.value,
                        confidence="",
                        remote_comment_id=comment.comment_id,
                        raw_review_path=raw_rel,
                        wait_time_sec=round(wait_time_sec, 4),
                        is_hash_valid=0,
                        created_at=utc_now_iso(),
                    )
                    self.db.insert_cloud_review(record)
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.ERROR,
                is_hash_valid=False,
                review_record=record,
                format_error=str(exc),
                feedback_summary=f"Malformed reviewer YAML: {exc}",
            )

        if existing_record is None:
            review_id = f"rev-{uuid.uuid4().hex[:12]}"
            reviews_dir = self.ledger_repo_dir / "reviews"
            reviews_dir.mkdir(parents=True, exist_ok=True)
            raw_rel = f"reviews/{review_id}.md"
            (self.ledger_repo_dir / raw_rel).write_text(comment.body, encoding="utf-8")
        else:
            raw_rel = existing_record.raw_review_path

        if parsed.reviewer_model_id != expected_model_id:
            if existing_record is not None:
                record = existing_record
            else:
                record = CloudReviewRecord(
                    review_id=review_id,
                    run_id=run_id,
                    candidate_id=candidate.candidate_id,
                    reviewed_patch_sha256=parsed.target_patch_sha256,
                    reviewer_model_id=expected_model_id,
                    decision=parsed.decision,
                    confidence=parsed.confidence,
                    remote_comment_id=comment.comment_id,
                    raw_review_path=raw_rel,
                    wait_time_sec=round(wait_time_sec, 4),
                    is_hash_valid=0,
                    created_at=utc_now_iso(),
                )
                self.db.insert_cloud_review(record)
            mismatch_detail = (
                f"Reviewer model mismatch for login {comment.author!r}: "
                f"reported {parsed.reviewer_model_id!r} != expected {expected_model_id!r}"
            )
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.ERROR,
                is_hash_valid=False,
                review_record=record,
                parsed_review=parsed,
                format_error=mismatch_detail,
                feedback_summary=mismatch_detail,
                is_authorized=True,
                is_model_mismatch=True,
            )

        # Strict candidate_id + patch SHA-256 + review_request_id verification (DESIGN.md 6.2, AT-11, CG-04)
        is_candidate_valid = parsed.target_candidate_id == candidate.candidate_id
        is_patch_hash_valid = (
            parsed.target_patch_sha256 == candidate.patch_sha256.lower()
        )
        is_request_id_valid = (
            expected_review_request_id is not None
            and parsed.review_request_id == expected_review_request_id.lower()
        )
        is_hash_valid = is_candidate_valid and is_patch_hash_valid and is_request_id_valid

        if existing_record is not None:
            record = existing_record
        else:
            record = CloudReviewRecord(
                review_id=review_id,
                run_id=run_id,
                candidate_id=candidate.candidate_id,
                reviewed_patch_sha256=parsed.target_patch_sha256,
                reviewer_model_id=expected_model_id,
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
            # Unconditionally invalidate stale/mismatched approval/review and demand re-review
            mismatch_parts: list[str] = []
            if not is_candidate_valid:
                mismatch_parts.append(
                    f"candidate {parsed.target_candidate_id} != current {candidate.candidate_id}"
                )
            if not is_patch_hash_valid:
                mismatch_parts.append(
                    f"reviewed {parsed.target_patch_sha256[:12]} != current {candidate.patch_sha256[:12]}"
                )
            if not is_request_id_valid:
                expected_display = (
                    expected_review_request_id
                    if expected_review_request_id is not None
                    else "(undetermined)"
                )
                mismatch_parts.append(
                    f"review_request_id {parsed.review_request_id} != expected {expected_display}"
                )
            mismatch_detail = "; ".join(mismatch_parts)
            self.db.update_candidate_disposition(
                candidate.candidate_id,
                gate2_decision=Gate2Decision.STALE_HASH.value,
                rejection_reason=f"STALE_HASH: {mismatch_detail}",
            )
            return ReviewEvaluationOutcome(
                gate2_decision=Gate2Decision.STALE_HASH,
                is_hash_valid=False,
                review_record=record,
                parsed_review=parsed,
                requires_rereview=True,
                feedback_summary=(
                    f"Stale/mismatched target ({mismatch_detail}); "
                    f"re-review required for {candidate.candidate_id} ({candidate.patch_sha256[:12]})"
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
