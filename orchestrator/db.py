"""SQLite persistence layer (WAL, synchronous=FULL, foreign_keys=ON)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from orchestrator.models import (
    CandidateRecord,
    CloudReviewRecord,
    IndependentEvaluationRecord,
    RunRecord,
    RunState,
    TaskRecord,
)

DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "state" / "schema.sql"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class SwarmDB:
    """Single-process SQLite DAL enforcing schema invariants and durability pragmas."""

    def __init__(self, db_path: Path, schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
        self.db_path = Path(db_path)
        self.schema_path = Path(schema_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_connection()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def close(self) -> None:
        self._conn.close()

    def initialize(self) -> None:
        sql = self.schema_path.read_text(encoding="utf-8")
        self._conn.executescript(sql)
        # executescript resets connection pragmas if needed; re-assert pragmas explicitly
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = FULL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")

    def get_pragmas(self) -> dict[str, Any]:
        return {
            "journal_mode": self._conn.execute("PRAGMA journal_mode;").fetchone()[0],
            "synchronous": self._conn.execute("PRAGMA synchronous;").fetchone()[0],
            "foreign_keys": self._conn.execute("PRAGMA foreign_keys;").fetchone()[0],
        }

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            yield self._conn
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

    def backup_to(self, dest_path: Path) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_conn = sqlite3.connect(str(dest_path))
        try:
            self._conn.backup(dest_conn)
        finally:
            dest_conn.close()
        return dest_path

    # --- Tasks ---

    def upsert_task(self, task: TaskRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, split, snapshot_sha, difficulty, difficulty_weight,
                    spec_path, gate1_profile_path, hidden_eval_dir
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    split = excluded.split,
                    snapshot_sha = excluded.snapshot_sha,
                    difficulty = excluded.difficulty,
                    difficulty_weight = excluded.difficulty_weight,
                    spec_path = excluded.spec_path,
                    gate1_profile_path = excluded.gate1_profile_path,
                    hidden_eval_dir = excluded.hidden_eval_dir
                """,
                (
                    task.task_id,
                    task.split,
                    task.snapshot_sha,
                    task.difficulty,
                    task.difficulty_weight,
                    task.spec_path,
                    task.gate1_profile_path,
                    task.hidden_eval_dir,
                ),
            )

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        return TaskRecord(**dict(row))

    def list_tasks(self, split: str | None = None) -> list[TaskRecord]:
        if split:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE split = ? ORDER BY task_id", (split,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM tasks ORDER BY task_id").fetchall()
        return [TaskRecord(**dict(r)) for r in rows]

    # --- Runs ---

    def create_run(self, run: RunRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, experiment_freeze_sha256, task_id, arm, state,
                    agent_verdict, agent_evidence_ref, selected_candidate_id,
                    ledger_git_sha, wall_time_sec, gpu_occupancy_sec, cloud_wait_sec,
                    local_prompt_tokens, local_completion_tokens,
                    cloud_prompt_tokens, cloud_completion_tokens,
                    retry_count, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.experiment_freeze_sha256,
                    run.task_id,
                    run.arm,
                    run.state,
                    run.agent_verdict,
                    run.agent_evidence_ref,
                    run.selected_candidate_id,
                    run.ledger_git_sha,
                    run.wall_time_sec,
                    run.gpu_occupancy_sec,
                    run.cloud_wait_sec,
                    run.local_prompt_tokens,
                    run.local_completion_tokens,
                    run.cloud_prompt_tokens,
                    run.cloud_completion_tokens,
                    run.retry_count,
                    run.started_at,
                    run.finished_at,
                ),
            )

    def get_run(self, run_id: str) -> RunRecord | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        return RunRecord(**dict(row))

    def list_runs(self, state: str | None = None) -> list[RunRecord]:
        if state:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE state = ? ORDER BY run_id", (state,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
        return [RunRecord(**dict(r)) for r in rows]

    def list_active_runs(self) -> list[RunRecord]:
        states = tuple(s.value for s in RunState.active_states())
        placeholders = ",".join("?" for _ in states)
        rows = self._conn.execute(
            f"SELECT * FROM runs WHERE state IN ({placeholders}) ORDER BY run_id",
            states,
        ).fetchall()
        return [RunRecord(**dict(r)) for r in rows]

    def update_run_state(
        self,
        run_id: str,
        *,
        state: str,
        ledger_git_sha: str | None = None,
        agent_verdict: str | None = None,
        agent_evidence_ref: str | None = None,
        selected_candidate_id: str | None = None,
        wall_time_sec: float | None = None,
        gpu_occupancy_sec: float | None = None,
        cloud_wait_sec: float | None = None,
        local_prompt_tokens: int | None = None,
        local_completion_tokens: int | None = None,
        cloud_prompt_tokens: int | None = None,
        cloud_completion_tokens: int | None = None,
        retry_count: int | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        fields: list[str] = ["state = ?"]
        values: list[Any] = [state]
        optional_map = {
            "ledger_git_sha": ledger_git_sha,
            "agent_verdict": agent_verdict,
            "agent_evidence_ref": agent_evidence_ref,
            "selected_candidate_id": selected_candidate_id,
            "wall_time_sec": wall_time_sec,
            "gpu_occupancy_sec": gpu_occupancy_sec,
            "cloud_wait_sec": cloud_wait_sec,
            "local_prompt_tokens": local_prompt_tokens,
            "local_completion_tokens": local_completion_tokens,
            "cloud_prompt_tokens": cloud_prompt_tokens,
            "cloud_completion_tokens": cloud_completion_tokens,
            "retry_count": retry_count,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        for col, val in optional_map.items():
            if val is not None:
                fields.append(f"{col} = ?")
                values.append(val)
        values.append(run_id)
        with self.transaction() as conn:
            cur = conn.execute(
                f"UPDATE runs SET {', '.join(fields)} WHERE run_id = ?", values
            )
            if cur.rowcount != 1:
                raise KeyError(f"Run not found: {run_id}")

    # --- Candidates ---

    def insert_candidate(self, cand: CandidateRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO candidates (
                    candidate_id, run_id, iteration_no, worker_slot,
                    patch_path, patch_sha256, gate1_passed,
                    gate1_duration_sec, gate1_peak_rss_mib,
                    gate2_decision, disposition, rejection_reason, created_at,
                    gate1_non_reproduced_paths
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cand.candidate_id,
                    cand.run_id,
                    cand.iteration_no,
                    cand.worker_slot,
                    cand.patch_path,
                    cand.patch_sha256,
                    cand.gate1_passed,
                    cand.gate1_duration_sec,
                    cand.gate1_peak_rss_mib,
                    cand.gate2_decision,
                    cand.disposition,
                    cand.rejection_reason,
                    cand.created_at,
                    cand.gate1_non_reproduced_paths,
                ),
            )

    def update_candidate_disposition(
        self,
        candidate_id: str,
        *,
        gate2_decision: str | None = None,
        disposition: str | None = None,
        rejection_reason: str | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if gate2_decision is not None:
            fields.append("gate2_decision = ?")
            values.append(gate2_decision)
        if disposition is not None:
            fields.append("disposition = ?")
            values.append(disposition)
        if rejection_reason is not None:
            fields.append("rejection_reason = ?")
            values.append(rejection_reason)
        if not fields:
            return
        values.append(candidate_id)
        with self.transaction() as conn:
            cur = conn.execute(
                f"UPDATE candidates SET {', '.join(fields)} WHERE candidate_id = ?",
                values,
            )
            if cur.rowcount != 1:
                raise KeyError(f"Candidate not found: {candidate_id}")

    def get_candidate(self, candidate_id: str) -> CandidateRecord | None:
        row = self._conn.execute(
            "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
        ).fetchone()
        if row is None:
            return None
        return CandidateRecord(**dict(row))

    def list_candidates_for_run(self, run_id: str) -> list[CandidateRecord]:
        rows = self._conn.execute(
            "SELECT * FROM candidates WHERE run_id = ? ORDER BY iteration_no, candidate_id",
            (run_id,),
        ).fetchall()
        return [CandidateRecord(**dict(r)) for r in rows]

    # --- Cloud Reviews ---

    def insert_cloud_review(self, review: CloudReviewRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO cloud_reviews (
                    review_id, run_id, candidate_id, reviewed_patch_sha256,
                    reviewer_model_id, decision, confidence, remote_comment_id,
                    raw_review_path, wait_time_sec, is_hash_valid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review.review_id,
                    review.run_id,
                    review.candidate_id,
                    review.reviewed_patch_sha256,
                    review.reviewer_model_id,
                    review.decision,
                    review.confidence,
                    review.remote_comment_id,
                    review.raw_review_path,
                    review.wait_time_sec,
                    review.is_hash_valid,
                    review.created_at,
                ),
            )

    def list_cloud_reviews(self, candidate_id: str) -> list[CloudReviewRecord]:
        rows = self._conn.execute(
            "SELECT * FROM cloud_reviews WHERE candidate_id = ? ORDER BY created_at",
            (candidate_id,),
        ).fetchall()
        return [CloudReviewRecord(**dict(r)) for r in rows]

    # --- Independent Evaluations ---

    def insert_independent_evaluation(self, ev: IndependentEvaluationRecord) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO independent_evaluations (
                    candidate_id, run_id, evaluated_patch_sha256,
                    hidden_tests_passed, ci_full_harness_passed,
                    spec_coverage_score, minimality_score, root_cause_score,
                    independent_verdict, evaluator_log_path, evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.candidate_id,
                    ev.run_id,
                    ev.evaluated_patch_sha256,
                    ev.hidden_tests_passed,
                    ev.ci_full_harness_passed,
                    ev.spec_coverage_score,
                    ev.minimality_score,
                    ev.root_cause_score,
                    ev.independent_verdict,
                    ev.evaluator_log_path,
                    ev.evaluated_at,
                ),
            )
            return int(cur.lastrowid)

    def get_independent_evaluation(
        self, candidate_id: str
    ) -> IndependentEvaluationRecord | None:
        row = self._conn.execute(
            "SELECT * FROM independent_evaluations WHERE candidate_id = ?",
            (candidate_id,),
        ).fetchone()
        if row is None:
            return None
        return IndependentEvaluationRecord(**dict(row))

    def list_independent_evaluations(
        self, run_id: str | None = None
    ) -> list[IndependentEvaluationRecord]:
        if run_id:
            rows = self._conn.execute(
                "SELECT * FROM independent_evaluations WHERE run_id = ? ORDER BY eval_id",
                (run_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM independent_evaluations ORDER BY eval_id"
            ).fetchall()
        return [IndependentEvaluationRecord(**dict(r)) for r in rows]

    # --- External Ops & Attempts ---

    def get_external_op(self, idem_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM external_ops WHERE idem_key = ?", (idem_key,)
        ).fetchone()
        return dict(row) if row is not None else None

    def list_pending_external_ops(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM external_ops WHERE status = 'PENDING' ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]

    def create_external_op_if_absent(
        self, idem_key: str, run_id: str, logical_op_type: str, target_ref: str
    ) -> dict[str, Any]:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO external_ops (
                    idem_key, run_id, logical_op_type, target_ref, status, created_at
                ) VALUES (?, ?, ?, ?, 'PENDING', ?)
                """,
                (idem_key, run_id, logical_op_type, target_ref, utc_now_iso()),
            )
            row = conn.execute(
                "SELECT * FROM external_ops WHERE idem_key = ?", (idem_key,)
            ).fetchone()
            return dict(row)

    def mark_external_op_status(
        self, idem_key: str, status: str, remote_id: str | None = None
    ) -> None:
        committed_at = utc_now_iso() if status == "COMMITTED" else None
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE external_ops
                SET status = ?, remote_id = COALESCE(?, remote_id),
                    committed_at = COALESCE(?, committed_at)
                WHERE idem_key = ?
                """,
                (status, remote_id, committed_at, idem_key),
            )

    def record_op_attempt(
        self,
        idem_key: str,
        outcome: str,
        *,
        started_at: str,
        finished_at: str | None = None,
        error_detail: str | None = None,
    ) -> int:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) AS max_no FROM op_attempts WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
            next_no = int(row["max_no"]) + 1
            conn.execute(
                """
                INSERT INTO op_attempts (
                    idem_key, attempt_no, started_at, finished_at, outcome, error_detail
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    idem_key,
                    next_no,
                    started_at,
                    finished_at or utc_now_iso(),
                    outcome,
                    error_detail,
                ),
            )
            return next_no

    def list_op_attempts(self, idem_key: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM op_attempts WHERE idem_key = ? ORDER BY attempt_no",
            (idem_key,),
        ).fetchall()
        return [dict(r) for r in rows]
