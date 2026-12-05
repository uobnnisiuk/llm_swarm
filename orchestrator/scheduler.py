"""4-Arm Experiment Scheduler and Startup Crash-Reconcile.

Reference: DESIGN.md Section 4, DEPLOYMENT.md Section 3.2, ACCEPTANCE_TESTS.md AT-13, AT-14.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.models import (
    Arm,
    CandidateDisposition,
    ExperimentFreezeConfig,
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


def reconcile_on_startup(
    db: SwarmDB,
    sync: LedgerSyncBackup,
    *,
    expected_freeze_sha256: str | None = None,
) -> ReconcileReport:
    """Verify Fail-Closed Git/SQLite consistency and recover interrupted active runs safely.

    Rules (DEPLOYMENT.md 3.2, SR-04, AT-13, AT-14, CG-06 G7):
    1. If ANY run references a ledger_git_sha missing from Git ledger_repo -> Fail-Closed!
    2. If expected_freeze_sha256 is provided and ANY active run to be recovered has a different
       experiment_freeze_sha256 -> Fail-Closed (FreezeManifestMismatchError) before mutating state!
    3. For active non-terminal runs (GENERATING, GATE1_VERIFYING, GATE2_REVIEWING, REFINING):
       - Record a reconcile audit event and reset safely to QUEUED so the state machine resumes
         from the last committed iteration without duplicating committed candidates or external ops.
       - Any candidate left in PENDING_GATE2 from an interrupted run is preserved for Check-Before-Act
         or marked SUPERSEDED when superseded by a resumed iteration.
    """
    checked = sync.verify_integrity_fail_closed()
    report = ReconcileReport(checked_git_shas=checked)

    pending_ops = db.list_pending_external_ops()
    report.pending_external_ops = [op["idem_key"] for op in pending_ops]

    active_runs = db.list_active_runs()
    if expected_freeze_sha256 is not None:
        for run in active_runs:
            if run.experiment_freeze_sha256 != expected_freeze_sha256:
                raise FreezeManifestMismatchError(
                    run.run_id,
                    run.experiment_freeze_sha256,
                    expected_freeze_sha256,
                )

    for run in active_runs:
        prev_state = run.state
        # Mark any dangling PENDING_GATE2 candidate as SUPERSEDED only if interrupted before Gate 2 commit
        for cand in db.list_candidates_for_run(run.run_id):
            if cand.disposition == CandidateDisposition.PENDING_GATE2.value and prev_state != RunState.GATE2_REVIEWING.value:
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
                "pending_external_ops_count": len(
                    [op for op in pending_ops if op["run_id"] == run.run_id]
                ),
            },
        )
        report.recovered_runs.append(
            {"run_id": run.run_id, "previous_state": prev_state, "recovered_to": RunState.QUEUED.value}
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
        """Reconcile on startup, verify freeze hashes fail-closed, then execute QUEUED runs."""
        reconcile_on_startup(
            self.db,
            self.sync,
            expected_freeze_sha256=self.freeze_sha256,
        )
        queued_runs = self.db.list_runs(state=RunState.QUEUED.value)
        for run in queued_runs:
            self.verify_run_freeze_sha256(run)
        completed: list[RunRecord] = []
        for run in queued_runs:
            result = self.state_machine.execute_run(run.run_id)
            completed.append(result)
        return completed
