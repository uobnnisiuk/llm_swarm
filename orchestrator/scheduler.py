"""4-Arm Experiment Scheduler and Startup Crash-Reconcile.

Reference: DESIGN.md Section 4, DEPLOYMENT.md Section 3.2, ACCEPTANCE_TESTS.md AT-13, AT-14.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orchestrator.cloud_review_client import CloudReviewClient
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.idempotency import compute_idem_key
from orchestrator.models import (
    Arm,
    AttemptOutcome,
    CandidateDisposition,
    ExperimentFreezeConfig,
    ExternalOpStatus,
    RunRecord,
    RunState,
)
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup


class FreezeManifestMismatchError(RuntimeError):
    """Fail-closed error raised when an existing run's freeze hash differs from the current manifest."""

    def __init__(
        self,
        run_id: str,
        recorded_freeze_sha256: str,
        current_freeze_sha256: str,
    ) -> None:
        self.run_id = run_id
        self.recorded_freeze_sha256 = recorded_freeze_sha256
        self.current_freeze_sha256 = current_freeze_sha256
        super().__init__(
            f"Freeze manifest hash mismatch for run {run_id!r}: "
            f"recorded={recorded_freeze_sha256!r}, current={current_freeze_sha256!r}"
        )


@dataclass
class ReconcileReport:
    checked_git_shas: list[str] = field(default_factory=list)
    recovered_runs: list[dict[str, Any]] = field(default_factory=list)
    pending_external_ops: list[str] = field(default_factory=list)
    reconnected_gate2_runs: list[dict[str, Any]] = field(default_factory=list)
    reconciled_external_ops: list[dict[str, Any]] = field(default_factory=list)
    non_terminal_candidates: list[str] = field(default_factory=list)
    pending_evaluation_runs: list[str] = field(default_factory=list)


def _list_external_ops_for_run(db: SwarmDB, run_id: str) -> list[dict[str, Any]]:
    rows = db._conn.execute(
        "SELECT * FROM external_ops WHERE run_id = ? ORDER BY created_at, idem_key",
        (run_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _reconcile_pending_external_ops(
    db: SwarmDB,
    cloud_client: CloudReviewClient | None,
) -> list[dict[str, Any]]:
    """Verify PENDING external ops against recorded idem_key and remote state before any re-issue."""
    pending_ops = db.list_pending_external_ops()
    # Reconcile PR creation ops before comment ops so pr_id is resolved first.
    ordered_ops = sorted(
        pending_ops,
        key=lambda op: (0 if op["logical_op_type"] == "CREATE_PR" else 1, op["created_at"], op["idem_key"]),
    )
    results: list[dict[str, Any]] = []

    for op in ordered_ops:
        idem_key = str(op["idem_key"])
        run_id = str(op["run_id"])
        op_type = str(op["logical_op_type"])
        if cloud_client is None:
            results.append(
                {
                    "idem_key": idem_key,
                    "run_id": run_id,
                    "logical_op_type": op_type,
                    "status": ExternalOpStatus.PENDING.value,
                    "remote_id": op.get("remote_id"),
                    "action": "deferred_no_cloud_client",
                }
            )
            continue

        started_at = utc_now_iso()
        try:
            remote_id: str | None = None
            if op_type == "CREATE_PR":
                remote_id = cloud_client.transport.find_pr_by_idem_key(idem_key)
            elif op_type in ("POST_REVIEW_REQUEST", "POST_FORMAT_REPAIR"):
                pr_idem_key = compute_idem_key(run_id, "CREATE_PR", f"pr:{run_id}")
                pr_op = db.get_external_op(pr_idem_key)
                pr_id: str | None = None
                if pr_op and pr_op.get("remote_id"):
                    pr_id = str(pr_op["remote_id"])
                elif pr_op is not None:
                    pr_id = cloud_client.transport.find_pr_by_idem_key(pr_idem_key)
                if pr_id is not None:
                    remote_id = cloud_client.transport.find_comment_by_idem_key(pr_id, idem_key)
        except Exception as exc:
            db.record_op_attempt(
                idem_key,
                AttemptOutcome.TRANSIENT_ERROR.value,
                started_at=started_at,
                error_detail=f"Startup reconcile remote check failed: {exc}",
            )
            results.append(
                {
                    "idem_key": idem_key,
                    "run_id": run_id,
                    "logical_op_type": op_type,
                    "status": ExternalOpStatus.PENDING.value,
                    "remote_id": None,
                    "action": "remote_check_failed",
                    "error": str(exc),
                }
            )
            continue

        if remote_id is not None:
            db.record_op_attempt(
                idem_key,
                AttemptOutcome.DUPLICATE_DETECTED.value,
                started_at=started_at,
                error_detail=f"Startup reconcile found existing remote_id={remote_id}",
            )
            db.mark_external_op_status(
                idem_key,
                ExternalOpStatus.COMMITTED.value,
                remote_id=remote_id,
            )
            results.append(
                {
                    "idem_key": idem_key,
                    "run_id": run_id,
                    "logical_op_type": op_type,
                    "status": ExternalOpStatus.COMMITTED.value,
                    "remote_id": remote_id,
                    "action": "reconciled_from_remote",
                }
            )
        else:
            results.append(
                {
                    "idem_key": idem_key,
                    "run_id": run_id,
                    "logical_op_type": op_type,
                    "status": ExternalOpStatus.PENDING.value,
                    "remote_id": None,
                    "action": "verified_absent_on_remote",
                }
            )

    return results


def reconcile_on_startup(
    db: SwarmDB,
    sync: LedgerSyncBackup,
    *,
    expected_freeze_sha256: str | None = None,
    cloud_client: CloudReviewClient | None = None,
) -> ReconcileReport:
    """Verify Fail-Closed Git/SQLite consistency and reconcile non-terminal runs/candidates/ops.

    Rules (DEPLOYMENT.md 3.2, SR-04, AT-13, AT-14, CG-06 G7, CG-07 S1):
    1. If ANY run references a ledger_git_sha missing from Git ledger_repo -> Fail-Closed!
    2. If expected_freeze_sha256 is provided and ANY active run to be recovered has a different
       experiment_freeze_sha256 -> Fail-Closed (FreezeManifestMismatchError) before mutating state!
    3. Reconcile PENDING external_ops against recorded idem_key and remote state (when cloud_client
       is available) before any re-issue.
    4. For non-terminal active runs:
       - Runs with PENDING_GATE2 candidates in GATE2_REVIEWING (or with recorded external_ops)
         reconnect to their existing candidate and external_ops/remote_id in GATE2_REVIEWING
         without creating new candidates or duplicate review requests.
       - Runs that have already started external_ops without a PENDING_GATE2 candidate resume
         from REFINING rather than being reset to QUEUED.
       - ONLY runs that have NOT started any external_ops are reset to QUEUED.
    """
    checked = sync.verify_integrity_fail_closed()
    report = ReconcileReport(checked_git_shas=checked)

    active_runs = db.list_active_runs()
    if expected_freeze_sha256 is not None:
        for run in active_runs:
            if run.experiment_freeze_sha256 != expected_freeze_sha256:
                raise FreezeManifestMismatchError(
                    run.run_id,
                    run.experiment_freeze_sha256,
                    expected_freeze_sha256,
                )

    report.reconciled_external_ops = _reconcile_pending_external_ops(db, cloud_client)
    remaining_pending_ops = db.list_pending_external_ops()
    report.pending_external_ops = [op["idem_key"] for op in remaining_pending_ops]
    report.pending_evaluation_runs = [
        r.run_id for r in db.list_runs(state=RunState.COMPLETED_AGENT_PHASE.value)
    ]

    for run in active_runs:
        prev_state = run.state
        cands = db.list_candidates_for_run(run.run_id)
        pending_gate2_cands = [
            c for c in cands if c.disposition == CandidateDisposition.PENDING_GATE2.value
        ]
        report.non_terminal_candidates.extend(c.candidate_id for c in pending_gate2_cands)

        run_ops = _list_external_ops_for_run(db, run.run_id)
        has_external_ops = len(run_ops) > 0
        run_pending_ops = [
            op for op in run_ops if op["status"] == ExternalOpStatus.PENDING.value
        ]

        pr_ops = [op for op in run_ops if op["logical_op_type"] == "CREATE_PR"]
        pr_op = pr_ops[-1] if pr_ops else None

        if pending_gate2_cands and (
            prev_state == RunState.GATE2_REVIEWING.value or has_external_ops
        ):
            target_cand = pending_gate2_cands[-1]
            for older_cand in pending_gate2_cands[:-1]:
                db.update_candidate_disposition(
                    older_cand.candidate_id,
                    disposition=CandidateDisposition.SUPERSEDED.value,
                    rejection_reason=f"Superseded by {target_cand.candidate_id} during startup reconcile",
                )

            req_prefix = f"{target_cand.candidate_id}:{target_cand.patch_sha256[:12]}:"
            matched_req_ops = [
                op
                for op in run_ops
                if op["logical_op_type"] == "POST_REVIEW_REQUEST"
                and str(op["target_ref"]).startswith(req_prefix)
            ]
            matched_req_op = matched_req_ops[-1] if matched_req_ops else None

            sync.commit_state_transition(
                run.run_id,
                new_state=RunState.GATE2_REVIEWING.value,
                audit_event={
                    "event": "startup_reconcile_reconnected_gate2",
                    "run_id": run.run_id,
                    "previous_state": prev_state,
                    "candidate_id": target_cand.candidate_id,
                    "pr_remote_id": pr_op["remote_id"] if pr_op else None,
                    "review_request_idem_key": matched_req_op["idem_key"] if matched_req_op else None,
                    "review_request_remote_id": matched_req_op["remote_id"] if matched_req_op else None,
                    "pending_external_ops_count": len(run_pending_ops),
                },
            )
            reconnected_entry = {
                "run_id": run.run_id,
                "previous_state": prev_state,
                "recovered_to": RunState.GATE2_REVIEWING.value,
                "action": "reconnect_gate2",
                "candidate_id": target_cand.candidate_id,
                "pr_remote_id": pr_op["remote_id"] if pr_op else None,
                "review_request_idem_key": matched_req_op["idem_key"] if matched_req_op else None,
                "review_request_remote_id": matched_req_op["remote_id"] if matched_req_op else None,
            }
            report.reconnected_gate2_runs.append(reconnected_entry)
            report.recovered_runs.append(reconnected_entry)
            continue

        if has_external_ops:
            # Never reset a run that already started external operations back to QUEUED.
            sync.commit_state_transition(
                run.run_id,
                new_state=RunState.REFINING.value,
                audit_event={
                    "event": "startup_reconcile_resumed_checkpoint",
                    "run_id": run.run_id,
                    "previous_state": prev_state,
                    "pr_remote_id": pr_op["remote_id"] if pr_op else None,
                    "pending_external_ops_count": len(run_pending_ops),
                },
            )
            report.recovered_runs.append(
                {
                    "run_id": run.run_id,
                    "previous_state": prev_state,
                    "recovered_to": RunState.REFINING.value,
                    "action": "resume_refining",
                }
            )
            continue

        # Only runs that have NOT started any external operations are reset to QUEUED.
        # SWARM-ADV-10 derivative (SR-22): supersede both PENDING_GATE2 and provisional
        # SELECTED_FINAL candidates from the interrupted attempt before re-queuing.
        for cand in cands:
            if cand.disposition in (
                CandidateDisposition.PENDING_GATE2.value,
                CandidateDisposition.SELECTED_FINAL.value,
            ):
                db.update_candidate_disposition(
                    cand.candidate_id,
                    disposition=CandidateDisposition.SUPERSEDED.value,
                    rejection_reason=f"Superseded during crash reconcile from {prev_state}",
                )

        sync.commit_state_transition(
            run.run_id,
            new_state=RunState.QUEUED.value,
            audit_event={
                "event": "startup_reconcile_recovered",
                "run_id": run.run_id,
                "previous_state": prev_state,
                "pending_external_ops_count": len(run_pending_ops),
            },
        )
        report.recovered_runs.append(
            {
                "run_id": run.run_id,
                "previous_state": prev_state,
                "recovered_to": RunState.QUEUED.value,
                "action": "reset_queued",
            }
        )

    return report


class ExperimentScheduler:
    """Schedules the 2x2 four-arm comparison across registered tasks with frozen config hash."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        sync: LedgerSyncBackup,
        freeze_cfg: ExperimentFreezeConfig,
        freeze_sha256: str,
        state_machine: RunStateMachine,
    ) -> None:
        self.db = db
        self.sync = sync
        self.freeze_cfg = freeze_cfg
        self.freeze_sha256 = freeze_sha256
        self.state_machine = state_machine

    def verify_run_freeze_sha256(self, run: RunRecord) -> None:
        """Fail-closed check ensuring an existing run matches the current freeze manifest hash."""
        if run.experiment_freeze_sha256 != self.freeze_sha256:
            raise FreezeManifestMismatchError(
                run.run_id,
                run.experiment_freeze_sha256,
                self.freeze_sha256,
            )

    def enqueue_matrix(
        self,
        task_ids: list[str],
        arms: list[Arm] | None = None,
        run_prefix: str = "run",
    ) -> list[str]:
        """Enqueue (task_id x arm) runs idempotently with identical experiment_freeze_sha256.

        If a run_id already exists, verifies its recorded experiment_freeze_sha256 matches
        the current freeze manifest hash and rejects mismatches fail-closed (CG-06 G7).
        """
        target_arms = arms or self.freeze_cfg.arms_enabled
        enqueued: list[str] = []
        for task_id in task_ids:
            for arm in target_arms:
                short_arm = arm.value.split("_")[0].lower()  # g1..g4
                run_id = f"{run_prefix}-{task_id.lower()}-{short_arm}"
                existing = self.db.get_run(run_id)
                if existing is not None:
                    self.verify_run_freeze_sha256(existing)
                else:
                    self.db.create_run(
                        RunRecord(
                            run_id=run_id,
                            experiment_freeze_sha256=self.freeze_sha256,
                            task_id=task_id,
                            arm=arm.value,
                            state=RunState.QUEUED.value,
                            started_at=None,
                        )
                    )
                    self.sync.commit_state_transition(
                        run_id,
                        new_state=RunState.QUEUED.value,
                        audit_event={
                            "event": "run_enqueued",
                            "run_id": run_id,
                            "task_id": task_id,
                            "arm": arm.value,
                            "experiment_freeze_sha256": self.freeze_sha256,
                            "enqueued_at": utc_now_iso(),
                        },
                    )
                enqueued.append(run_id)
        return enqueued

    def run_all_queued(self) -> list[RunRecord]:
        """Reconcile on startup, verify freeze hashes fail-closed, then execute QUEUED and resumed runs."""
        cloud_client = getattr(self.state_machine, "cloud_client", None)
        reconcile_on_startup(
            self.db,
            self.sync,
            expected_freeze_sha256=self.freeze_sha256,
            cloud_client=cloud_client,
        )
        runnable_states = {
            RunState.QUEUED.value,
            RunState.GATE2_REVIEWING.value,
            RunState.REFINING.value,
        }
        target_runs = [r for r in self.db.list_runs() if r.state in runnable_states]
        for run in target_runs:
            self.verify_run_freeze_sha256(run)
        completed: list[RunRecord] = []
        for run in target_runs:
            result = self.state_machine.execute_run(run.run_id)
            completed.append(result)
        return completed
