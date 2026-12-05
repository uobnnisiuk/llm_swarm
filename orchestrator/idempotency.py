"""Check-Before-Act idempotent external operation executor.

Reference: DESIGN.md Section 6.1, IMPLEMENTATION_PLAN.md Step 3, ACCEPTANCE_TESTS.md AT-12.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Callable

from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.models import AttemptOutcome, ExternalOpStatus

IDEM_MARKER_RE = re.compile(r"<!--\s*swarm-idem:\s*([0-9a-f]{24})\s*-->")


class TransientExternalError(RuntimeError):
    """Retryable external transport error (network timeout, crash-after-send, 5xx)."""


class FatalExternalError(RuntimeError):
    """Non-retryable external error (auth revoked, invalid repo, 4xx permanent)."""


def compute_idem_key(run_id: str, logical_op_type: str, target_ref: str) -> str:
    """Compute canonical 24-hex idem_key without attempt_no (DESIGN.md 6.1, SR-01)."""
    raw = f"{run_id}:{logical_op_type}:{target_ref}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def embed_idem_marker(body: str, idem_key: str) -> str:
    marker = f"<!-- swarm-idem: {idem_key} -->"
    if marker in body:
        return body
    return body.rstrip() + f"\n\n{marker}\n"


def extract_idem_marker(body: str) -> str | None:
    m = IDEM_MARKER_RE.search(body or "")
    return m.group(1) if m else None


@dataclass
class IdempotentResult:
    idem_key: str
    remote_id: str
    was_duplicate: bool
    already_committed: bool


class IdempotentOpExecutor:
    """Wraps external side effects (GitHub PR/comment creation) with Check-Before-Act."""

    def __init__(self, db: SwarmDB) -> None:
        self.db = db

    def execute(
        self,
        *,
        run_id: str,
        logical_op_type: str,
        target_ref: str,
        remote_lookup: Callable[[str], str | None],
        remote_create: Callable[[str], str],
    ) -> IdempotentResult:
        idem_key = compute_idem_key(run_id, logical_op_type, target_ref)
        op = self.db.create_external_op_if_absent(
            idem_key, run_id, logical_op_type, target_ref
        )

        # Already committed locally -> idempotent fast return
        if op["status"] == ExternalOpStatus.COMMITTED.value and op["remote_id"]:
            return IdempotentResult(
                idem_key=idem_key,
                remote_id=str(op["remote_id"]),
                was_duplicate=False,
                already_committed=True,
            )

        if op["status"] == ExternalOpStatus.FAILED_PERMANENT.value:
            raise FatalExternalError(
                f"External op {idem_key} previously failed permanently"
            )

        started_at = utc_now_iso()
        # Check-Before-Act: inspect remote for existing marker before creating
        try:
            existing_remote_id = remote_lookup(idem_key)
        except Exception as exc:
            self.db.record_op_attempt(
                idem_key,
                AttemptOutcome.TRANSIENT_ERROR.value,
                started_at=started_at,
                error_detail=f"remote_lookup failed: {exc}",
            )
            raise TransientExternalError(f"remote_lookup failed: {exc}") from exc

        if existing_remote_id is not None:
            self.db.record_op_attempt(
                idem_key,
                AttemptOutcome.DUPLICATE_DETECTED.value,
                started_at=started_at,
                error_detail=f"Found existing remote_id={existing_remote_id}",
            )
            self.db.mark_external_op_status(
                idem_key, ExternalOpStatus.COMMITTED.value, remote_id=existing_remote_id
            )
            return IdempotentResult(
                idem_key=idem_key,
                remote_id=existing_remote_id,
                was_duplicate=True,
                already_committed=False,
            )

        # Execute remote write
        try:
            created_remote_id = remote_create(idem_key)
        except FatalExternalError as exc:
            self.db.record_op_attempt(
                idem_key,
                AttemptOutcome.FATAL_ERROR.value,
                started_at=started_at,
                error_detail=str(exc),
            )
            self.db.mark_external_op_status(
                idem_key, ExternalOpStatus.FAILED_PERMANENT.value
            )
            raise
        except Exception as exc:
            self.db.record_op_attempt(
                idem_key,
                AttemptOutcome.TRANSIENT_ERROR.value,
                started_at=started_at,
                error_detail=str(exc),
            )
            raise TransientExternalError(str(exc)) from exc

        self.db.record_op_attempt(
            idem_key,
            AttemptOutcome.SUCCESS.value,
            started_at=started_at,
        )
        self.db.mark_external_op_status(
            idem_key, ExternalOpStatus.COMMITTED.value, remote_id=created_remote_id
        )
        return IdempotentResult(
            idem_key=idem_key,
            remote_id=created_remote_id,
            was_duplicate=False,
            already_committed=False,
        )
