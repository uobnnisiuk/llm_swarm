"""Run State Machine for Swarm Phase 1 (4-arm execution, 6-verdict classification, full metrics).

Reference: DESIGN.md Section 4 & 6.3, EXPERIMENT_PROTOCOL.md Section 2 & 4.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from orchestrator.cloud_review_client import CloudReviewClient, RemoteComment
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.gate1_runner import (
    PROTECTED_PATH_EXIT_CODE,
    WORKDIR_MISMATCH_EXIT_CODE,
    Gate1Result,
    Gate1Runner,
    check_protected_paths,
    compute_error_hash,
    diff_workdir_states,
    extract_candidate_patch,
    snapshot_workdir_state,
)
from orchestrator.idempotency import (
    FatalExternalError,
    TransientExternalError,
    extract_idem_marker,
)
from orchestrator.llm_client import (
    DEFAULT_MAX_CONTEXT_CHARS,
    DEFAULT_MAX_PREVIOUS_PATCH_CHARS,
    TRUNCATION_MARKER,
    GenerationRequest,
    GenerationResponse,
    LocalLLMClient,
    LocalLLMResourceError,
    collect_source_context,
)
from orchestrator.models import (
    AgentVerdict,
    Arm,
    AttemptOutcome,
    CandidateDisposition,
    CandidateRecord,
    ExperimentFreezeConfig,
    ExternalOpStatus,
    Gate2Decision,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import materialize_isolated_workspace


class WallClockTimeoutError(RuntimeError):
    """Raised when a run exceeds budgets.max_wall_time_per_run_sec."""


def _add_optional_tokens(current: int | None, delta: int | None) -> int | None:
    """Accumulate optional token counts while keeping missing (None) distinct from 0."""
    if delta is None:
        return current
    return (current or 0) + delta


@dataclass
class RunExecutionHooks:
    """Optional hooks for deterministic testing (e.g., AT-13 crash injection, mock cloud replies)."""

    on_state_entered: Callable[[str, str], None] | None = None
    on_review_requested: Callable[[str, str, CandidateRecord], list[RemoteComment]] | None = None


class RunStateMachine:
    """Executes a single experimental run through the Phase 1 state machine."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        sync_backup: LedgerSyncBackup,
        freeze_cfg: ExperimentFreezeConfig,
        llm_client: LocalLLMClient,
        gate1_runner: Gate1Runner,
        workdirs_root: Path,
        snapshots_dir: Path,
        cloud_client: CloudReviewClient | None = None,
        hooks: RunExecutionHooks | None = None,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_previous_patch_chars: int = DEFAULT_MAX_PREVIOUS_PATCH_CHARS,
        forbidden_terms: Sequence[str] | None = None,
    ) -> None:
        self.db = db
        self.sync = sync_backup
        self.freeze_cfg = freeze_cfg
        self.llm_client = llm_client
        self.gate1_runner = gate1_runner
        self.workdirs_root = Path(workdirs_root)
        self.snapshots_dir = Path(snapshots_dir)
        self.cloud_client = cloud_client
        self.hooks = hooks or RunExecutionHooks()
        self.max_context_chars = max_context_chars
        self.max_previous_patch_chars = max_previous_patch_chars
        self.forbidden_terms = tuple(forbidden_terms or ())

    def execute_run(self, run_id: str) -> RunRecord:
        run = self.db.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.state in (RunState.COMPLETED_AGENT_PHASE.value, RunState.EVALUATED.value):
            return run

        task = self.db.get_task(run.task_id)
        if task is None:
            raise KeyError(f"Task not found: {run.task_id}")

        arm = Arm(run.arm)
        spec_text = Path(task.spec_path).read_text(encoding="utf-8")
        snapshot_tar = self.snapshots_dir / f"{task.task_id}.tar"
        run_workdir_base = self.workdirs_root / run_id
        run_start_mono = time.monotonic()
        prior_wall = run.wall_time_sec
        run_deadline_mono = run_start_mono + max(
            0.0, self.freeze_cfg.budgets.max_wall_time_per_run_sec - prior_wall
        )

        # Cumulative metrics initialized from DB so resumed runs preserve counters.
        # Per-call usage counters track only calls observed in this process (SR-15).
        metrics: dict[str, Any] = {
            "gpu_occupancy_sec": run.gpu_occupancy_sec,
            "cloud_wait_sec": run.cloud_wait_sec,
            "local_prompt_tokens": run.local_prompt_tokens,
            "local_completion_tokens": run.local_completion_tokens,
            "cloud_prompt_tokens": run.cloud_prompt_tokens,
            "cloud_completion_tokens": run.cloud_completion_tokens,
            "local_usage_calls": 0,
            "local_usage_missing": 0,
            "cloud_usage_calls": 0,
            "cloud_usage_missing": 0,
            "retry_count": run.retry_count,
        }

        if not run.started_at:
            self.db.update_run_state(run_id, state=run.state, started_at=utc_now_iso())

        existing_cands = self.db.list_candidates_for_run(run_id)
        existing_ops = self._list_external_ops_for_run(run_id)
        iteration_no = max((c.iteration_no for c in existing_cands), default=0) + 1
        last_error_hash: str | None = None
        same_error_streak = 0
        feedback = ""
        previous_candidate_id: str | None = None
        previous_patch_text = ""
        pr_id: str | None = None
        seen_comment_ids: set[str] = set()

        resume_gate2_cand: CandidateRecord | None = None
        if arm.uses_cloud and run.state == RunState.GATE2_REVIEWING.value:
            pending_g2 = [
                c
                for c in existing_cands
                if c.disposition == CandidateDisposition.PENDING_GATE2.value
            ]
            if pending_g2:
                resume_gate2_cand = pending_g2[-1]
        elif run.state == RunState.REFINING.value and existing_cands:
            for cand in reversed(existing_cands):
                if cand.rejection_reason:
                    feedback = cand.rejection_reason
                    previous_candidate_id = cand.candidate_id
                    patch_file = self.sync.ledger_repo_dir / cand.patch_path
                    if patch_file.is_file():
                        previous_patch_text = patch_file.read_text(encoding="utf-8")
                    break

        # ADV-4: If a follow-up request op (format repair or stale-hash re-review) is still PENDING
        # for the resumed PENDING_GATE2 candidate, or if a recorded invalid review has no
        # corresponding follow-up op yet (crash window between recording and op creation), leave
        # the latest invalid review comment unseen so the wait loop re-evaluates it and issues the
        # follow-up op idempotently. Note that format repair / stale-hash re-review counters are
        # restored from COMMITTED ops on resume.
        requeue_comment_id: str | None = None
        if resume_gate2_cand is not None:
            requeue_comment_id = self._pending_followup_requeue_comment_id(
                resume_gate2_cand, existing_ops
            )

        for op in existing_ops:
            if op["logical_op_type"] == "CREATE_PR" and op.get("remote_id"):
                pr_id = str(op["remote_id"])
            elif op["logical_op_type"] in ("POST_REVIEW_REQUEST", "POST_FORMAT_REPAIR") and op.get("remote_id"):
                seen_comment_ids.add(str(op["remote_id"]))
        for cand in existing_cands:
            for rev in self.db.list_cloud_reviews(cand.candidate_id):
                if rev.remote_comment_id:
                    if (
                        resume_gate2_cand is not None
                        and cand.candidate_id == resume_gate2_cand.candidate_id
                        and rev.remote_comment_id == requeue_comment_id
                    ):
                        continue
                    seen_comment_ids.add(rev.remote_comment_id)

        def _elapsed_wall() -> float:
            return round(prior_wall + (time.monotonic() - run_start_mono), 4)

        def _remaining_wall() -> float:
            return run_deadline_mono - time.monotonic()

        def _check_timeout() -> None:
            if _elapsed_wall() > self.freeze_cfg.budgets.max_wall_time_per_run_sec:
                raise WallClockTimeoutError(
                    f"Run {run_id} exceeded max_wall_time_per_run_sec="
                    f"{self.freeze_cfg.budgets.max_wall_time_per_run_sec}"
                )

        def _effective_token_metrics() -> tuple[int | None, int | None, int | None, int | None]:
            local_pt = None if metrics["local_usage_missing"] > 0 else metrics["local_prompt_tokens"]
            local_ct = None if metrics["local_usage_missing"] > 0 else metrics["local_completion_tokens"]
            cloud_pt = None if metrics["cloud_usage_missing"] > 0 else metrics["cloud_prompt_tokens"]
            cloud_ct = None if metrics["cloud_usage_missing"] > 0 else metrics["cloud_completion_tokens"]
            return local_pt, local_ct, cloud_pt, cloud_ct

        def _channel_usage_detail(prefix: str) -> dict[str, Any]:
            calls = int(metrics[f"{prefix}_usage_calls"])
            missing = int(metrics[f"{prefix}_usage_missing"])
            obs_pt = metrics[f"{prefix}_prompt_tokens"]
            obs_ct = metrics[f"{prefix}_completion_tokens"]
            partial_missing = missing > 0 and (
                missing < calls or obs_pt is not None or obs_ct is not None
            )
            return {
                "calls": calls,
                "missing": missing,
                "observed_prompt_tokens": obs_pt,
                "observed_completion_tokens": obs_ct,
                "partial_missing": partial_missing,
            }

        def _transition(new_state: RunState, event: dict[str, Any], extra_paths: list[Path] | None = None, **updates: Any) -> None:
            local_pt, local_ct, cloud_pt, cloud_ct = _effective_token_metrics()
            self._clear_missing_run_token_columns(
                run_id,
                clear_local=metrics["local_usage_missing"] > 0,
                clear_cloud=metrics["cloud_usage_missing"] > 0,
            )
            merged_extra_paths: list[Path] = []
            seen_paths: set[Path] = set()
            for p in (
                list(extra_paths or [])
                + self._collect_run_review_paths(run_id)
                + self._collect_run_patch_paths(run_id)
            ):
                resolved_p = Path(p).resolve()
                if resolved_p not in seen_paths:
                    seen_paths.add(resolved_p)
                    merged_extra_paths.append(Path(p))
            self.sync.commit_state_transition(
                run_id,
                new_state=new_state.value,
                audit_event=event,
                extra_paths=merged_extra_paths or None,
                wall_time_sec=_elapsed_wall(),
                gpu_occupancy_sec=round(metrics["gpu_occupancy_sec"], 4),
                cloud_wait_sec=round(metrics["cloud_wait_sec"], 4),
                local_prompt_tokens=local_pt,
                local_completion_tokens=local_ct,
                cloud_prompt_tokens=cloud_pt,
                cloud_completion_tokens=cloud_ct,
                retry_count=metrics["retry_count"],
                **updates,
            )
            if self.hooks.on_state_entered:
                self.hooks.on_state_entered(run_id, new_state.value)

        def _finalize(
            verdict: AgentVerdict,
            *,
            selected_candidate: CandidateRecord | None = None,
            evidence_ref: str | None = None,
            reason: str = "",
            unresolved_risks: list[str] | None = None,
        ) -> RunRecord:
            finished_at = utc_now_iso()
            wall_sec = _elapsed_wall()
            local_pt, local_ct, cloud_pt, cloud_ct = _effective_token_metrics()
            # SWARM-ADV-10 (SR-03 / SR-19 / SR-22): Transition any remaining PENDING_GATE2
            # or unselected SELECTED_FINAL candidates to ABORTED_OPERATIONAL strictly at the
            # COMPLETED_AGENT_PHASE completion boundary so resumable mid-run states stay intact.
            aborted_candidate_ids: list[str] = []
            selected_cand_id = (
                selected_candidate.candidate_id if selected_candidate is not None else None
            )
            aborted_reason = (
                f"Run finalized with {verdict.value}: {reason}"
                if reason
                else f"Run finalized with {verdict.value}"
            )[:500]
            for cand in self.db.list_candidates_for_run(run_id):
                if cand.disposition == CandidateDisposition.PENDING_GATE2.value:
                    new_g2_decision = (
                        Gate2Decision.ERROR.value
                        if cand.gate2_decision == Gate2Decision.PENDING.value
                        else None
                    )
                    self.db.update_candidate_disposition(
                        cand.candidate_id,
                        gate2_decision=new_g2_decision,
                        disposition=CandidateDisposition.ABORTED_OPERATIONAL.value,
                        rejection_reason=(
                            cand.rejection_reason
                            if cand.rejection_reason
                            else aborted_reason
                        ),
                    )
                    aborted_candidate_ids.append(cand.candidate_id)
                elif (
                    cand.disposition == CandidateDisposition.SELECTED_FINAL.value
                    and cand.candidate_id != selected_cand_id
                ):
                    self.db.update_candidate_disposition(
                        cand.candidate_id,
                        disposition=CandidateDisposition.ABORTED_OPERATIONAL.value,
                        rejection_reason=(
                            cand.rejection_reason
                            if cand.rejection_reason
                            else aborted_reason
                        ),
                    )
                    aborted_candidate_ids.append(cand.candidate_id)
            claim_payload = {
                "schema_version": "claim-v1",
                "run_id": run_id,
                "task_id": task.task_id,
                "arm": arm.value,
                "experiment_freeze_sha256": run.experiment_freeze_sha256,
                "agent_verdict": verdict.value,
                "agent_evidence_ref": evidence_ref,
                "selected_candidate_id": selected_candidate.candidate_id if selected_candidate else None,
                "selected_patch_sha256": selected_candidate.patch_sha256 if selected_candidate else None,
                "independent_verdict": None,  # Populated upon EVALUATED (SR-08)
                "metrics": {
                    "wall_time_sec": wall_sec,
                    "gpu_occupancy_sec": round(metrics["gpu_occupancy_sec"], 4),
                    "cloud_wait_sec": round(metrics["cloud_wait_sec"], 4),
                    "local_prompt_tokens": local_pt,
                    "local_completion_tokens": local_ct,
                    "cloud_prompt_tokens": cloud_pt,
                    "cloud_completion_tokens": cloud_ct,
                    "retry_count": metrics["retry_count"],
                },
                "token_usage_detail": {
                    "local": _channel_usage_detail("local"),
                    "cloud": _channel_usage_detail("cloud"),
                },
                "unresolved_risks": unresolved_risks or [],
            }
            claim_path = self.sync.write_claim_json(run_id, claim_payload)
            _transition(
                RunState.COMPLETED_AGENT_PHASE,
                event={
                    "event": "completed_agent_phase",
                    "run_id": run_id,
                    "agent_verdict": verdict.value,
                    "selected_candidate_id": selected_candidate.candidate_id if selected_candidate else None,
                    "reason": reason,
                    "is_operational_failure": verdict.is_operational_failure,
                    "aborted_candidate_ids": aborted_candidate_ids,
                },
                extra_paths=[claim_path],
                agent_verdict=verdict.value,
                agent_evidence_ref=evidence_ref,
                selected_candidate_id=selected_candidate.candidate_id if selected_candidate else None,
                finished_at=finished_at,
            )
            return self.db.get_run(run_id)  # type: ignore[return-value]

        try:
            if resume_gate2_cand is not None:
                _check_timeout()
                if self.cloud_client is None:
                    return _finalize(
                        AgentVerdict.BLOCKED_EXTERNAL,
                        reason="CloudReviewClient not configured for cloud-enabled arm",
                    )
                chosen_cand = resume_gate2_cand
                chosen_patch_text = (
                    self.sync.ledger_repo_dir / chosen_cand.patch_path
                ).read_text(encoding="utf-8")
                pr_id = self.cloud_client.ensure_review_pr(
                    run_id=run_id,
                    task_id=task.task_id,
                    candidate=chosen_cand,
                    spec_summary=spec_text,
                    head_branch=f"swarm/{run_id}",
                    base_branch=f"swarm/base/{run_id}",
                    snapshot_tar=snapshot_tar,
                    patch_text=chosen_patch_text,
                )
                review_request_comment_id = self._reconnect_gate2_review_request(
                    run_id=run_id,
                    pr_id=pr_id,
                    candidate=chosen_cand,
                    patch_text=chosen_patch_text,
                    iteration_no=chosen_cand.iteration_no,
                    seen_comment_ids=seen_comment_ids,
                )
                if review_request_comment_id:
                    seen_comment_ids.add(review_request_comment_id)

                gate2_outcome = self._existing_gate2_outcome(chosen_cand)
                if gate2_outcome is None:
                    gate2_outcome = self._await_gate2_decision(
                        run_id=run_id,
                        pr_id=pr_id,
                        candidate=chosen_cand,
                        patch_text=chosen_patch_text,
                        seen_comment_ids=seen_comment_ids,
                        metrics=metrics,
                        check_timeout=_check_timeout,
                    )

                if gate2_outcome["status"] == "BLOCKED_EXTERNAL":
                    return _finalize(
                        AgentVerdict.BLOCKED_EXTERNAL,
                        reason=gate2_outcome["reason"],
                    )
                if gate2_outcome["status"] == "TIMEOUT":
                    return _finalize(
                        AgentVerdict.TIMEOUT,
                        reason=gate2_outcome["reason"],
                    )

                g2_dec_resumed: Gate2Decision = gate2_outcome["decision"]
                if g2_dec_resumed == Gate2Decision.APPROVED:
                    _check_timeout()
                    self.db.update_candidate_disposition(
                        chosen_cand.candidate_id,
                        gate2_decision=Gate2Decision.APPROVED.value,
                        disposition=CandidateDisposition.SELECTED_FINAL.value,
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_VERIFIED,
                        selected_candidate=chosen_cand,
                        reason="Approved by Gate 2 with exact patch SHA-256 match (resumed)",
                    )

                if g2_dec_resumed == Gate2Decision.REFUTE_HYPOTHESIS:
                    ev_ref = (
                        gate2_outcome.get("evidence_ref")
                        or f"reviews/{chosen_cand.candidate_id}.md"
                    )
                    self.db.update_candidate_disposition(
                        chosen_cand.candidate_id,
                        gate2_decision=Gate2Decision.REFUTE_HYPOTHESIS.value,
                        disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                        rejection_reason="Hypothesis refuted by Gate 2 cloud reviewer",
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_REFUTED,
                        evidence_ref=ev_ref,
                        reason="Refuted by Gate 2 cloud reviewer (resumed)",
                    )

                self.db.update_candidate_disposition(
                    chosen_cand.candidate_id,
                    gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
                    disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                    rejection_reason=str(
                        gate2_outcome.get("feedback", "REQUEST_CHANGES")
                    )[:500],
                )
                if metrics["retry_count"] >= self.freeze_cfg.budgets.max_retries_per_run:
                    return _finalize(
                        AgentVerdict.EXHAUSTED,
                        reason=(
                            f"Max retries ({self.freeze_cfg.budgets.max_retries_per_run}) "
                            "exhausted after Gate 2 REQUEST_CHANGES"
                        ),
                    )
                metrics["retry_count"] += 1
                feedback = str(
                    gate2_outcome.get("feedback", "Gate 2 requested changes")
                )
                previous_candidate_id = chosen_cand.candidate_id
                previous_patch_text = chosen_patch_text
                _transition(
                    RunState.REFINING,
                    event={
                        "event": "gate2_refining",
                        "candidate_id": chosen_cand.candidate_id,
                        "retry_count": metrics["retry_count"],
                        "resumed": True,
                    },
                )
                iteration_no = max(iteration_no, chosen_cand.iteration_no + 1)

            while True:
                _check_timeout()

                # --- GENERATING ---
                _transition(
                    RunState.GENERATING,
                    event={"event": "enter_generating", "iteration_no": iteration_no},
                )
                num_slots = self.freeze_cfg.budgets.parallel_slots_g3_g4 if arm.is_multi else 1
                slot_names = [f"qwen4-slot-{i + 1}" for i in range(num_slots)]

                # Materialize isolated workspace per slot (zero hidden_assets!),
                # carrying over the previous candidate's state on refinement iterations (P2).
                slot_workdirs: dict[str, Path] = {}
                slot_base_shas: dict[str, str] = {}
                slot_prev_applied: dict[str, bool] = {}
                for slot in slot_names:
                    ws = run_workdir_base / f"iter-{iteration_no}" / slot
                    if ws.exists():
                        shutil.rmtree(ws)
                    slot_base_shas[slot] = materialize_isolated_workspace(snapshot_tar, ws)
                    slot_prev_applied[slot] = _apply_previous_patch_if_safe(
                        ws,
                        previous_patch_text,
                        self.gate1_runner.protected_paths_file,
                        slot_base_shas[slot],
                    )
                    slot_workdirs[slot] = ws

                # Execute generation (parallel across slots for G3/G4)
                def _run_slot_gen(slot: str) -> tuple[str, GenerationResponse]:
                    source_files, ctx_meta = collect_source_context(
                        slot_workdirs[slot],
                        spec_text=spec_text,
                        feedback=feedback,
                        previous_patch_text=previous_patch_text,
                        max_context_chars=self.max_context_chars,
                        protected_paths_file=self.gate1_runner.protected_paths_file,
                        forbidden_terms=self.forbidden_terms,
                    )
                    req_prev_patch = previous_patch_text
                    prev_patch_truncated = False
                    if (
                        req_prev_patch
                        and self.max_previous_patch_chars > 0
                        and len(req_prev_patch) > self.max_previous_patch_chars
                    ):
                        if self.max_previous_patch_chars > len(TRUNCATION_MARKER):
                            req_prev_patch = (
                                req_prev_patch[
                                    : self.max_previous_patch_chars - len(TRUNCATION_MARKER)
                                ]
                                + TRUNCATION_MARKER
                            )
                        else:
                            req_prev_patch = req_prev_patch[: self.max_previous_patch_chars]
                        prev_patch_truncated = True
                    ctx_meta["previous_candidate_included"] = bool(
                        previous_candidate_id or req_prev_patch
                    )
                    ctx_meta["previous_candidate_id"] = previous_candidate_id
                    ctx_meta["previous_patch_applied_to_workdir"] = bool(
                        slot_prev_applied.get(slot, False)
                    )
                    ctx_meta["previous_patch_truncated"] = prev_patch_truncated
                    req = GenerationRequest(
                        run_id=run_id,
                        task_id=task.task_id,
                        iteration_no=iteration_no,
                        worker_slot=slot,
                        spec_text=spec_text,
                        feedback=feedback,
                        workdir=slot_workdirs[slot],
                        source_files=source_files,
                        previous_candidate_id=previous_candidate_id,
                        previous_patch_text=req_prev_patch,
                        context_metadata=ctx_meta,
                        forbidden_terms=self.forbidden_terms,
                    )
                    return slot, self.llm_client.generate(req)

                gen_results: list[tuple[str, GenerationResponse]] = []
                if num_slots > 1:
                    with ThreadPoolExecutor(max_workers=num_slots) as pool:
                        gen_results = list(pool.map(_run_slot_gen, slot_names))
                else:
                    gen_results = [_run_slot_gen(slot_names[0])]

                # Record local LLM metrics and check for hypothesis refutation
                refutation_hit: tuple[str, GenerationResponse] | None = None
                slot_write_errors: dict[str, str] = {}
                for slot, gres in gen_results:
                    metrics["gpu_occupancy_sec"] += gres.gpu_occupancy_sec
                    metrics["local_usage_calls"] += 1
                    if gres.prompt_tokens is None or gres.completion_tokens is None:
                        metrics["local_usage_missing"] += 1
                        self.sync.append_audit_event(
                            run_id,
                            {
                                "event": "token_usage_missing",
                                "channel": "local",
                                "run_id": run_id,
                                "iteration_no": iteration_no,
                                "worker_slot": slot,
                                "prompt_tokens": gres.prompt_tokens,
                                "completion_tokens": gres.completion_tokens,
                            },
                        )
                    metrics["local_prompt_tokens"] = _add_optional_tokens(
                        metrics["local_prompt_tokens"], gres.prompt_tokens
                    )
                    metrics["local_completion_tokens"] = _add_optional_tokens(
                        metrics["local_completion_tokens"], gres.completion_tokens
                    )
                    if gres.refute_hypothesis and gres.refutation_evidence:
                        refutation_hit = (slot, gres)
                    else:
                        try:
                            _apply_file_edits(slot_workdirs[slot], gres.file_edits)
                        except ValueError as exc:
                            slot_write_errors[slot] = str(exc)

                if refutation_hit is not None:
                    slot, gres = refutation_hit
                    ev_file = self.sync.ledger_repo_dir / "audit" / f"{run_id}_refutation_iter{iteration_no}.md"
                    ev_file.parent.mkdir(parents=True, exist_ok=True)
                    ev_file.write_text(str(gres.refutation_evidence), encoding="utf-8")
                    self.sync.commit_ledger(
                        f"audit({run_id}): record refutation evidence", paths=[ev_file]
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_REFUTED,
                        evidence_ref=f"audit/{ev_file.name}",
                        reason=f"Refuted by {slot}",
                    )

                _check_timeout()

                # --- GATE1_VERIFYING ---
                _transition(
                    RunState.GATE1_VERIFYING,
                    event={"event": "enter_gate1", "iteration_no": iteration_no, "slots": slot_names},
                )
                passed_entries: list[dict[str, Any]] = []
                failed_results: list[tuple[CandidateRecord, Gate1Result, str]] = []
                patch_files_created: list[Path] = []

                for slot_idx, (slot, _gres) in enumerate(gen_results, start=1):
                    _check_timeout()
                    ws = slot_workdirs[slot]
                    base_sha = slot_base_shas[slot]

                    if slot in slot_write_errors:
                        msg = f"[GATE1_FAIL:WRITE_SCOPE_VIOLATION] {slot_write_errors[slot]}"
                        g1_res = Gate1Result(
                            passed=False,
                            exit_code=PROTECTED_PATH_EXIT_CODE,
                            duration_sec=None,
                            peak_rss_mib=None,
                            failed_step="write_scope_check",
                            error_hash=compute_error_hash(
                                "write_scope_check", PROTECTED_PATH_EXIT_CODE, msg, ""
                            ),
                            error_summary=msg,
                        )
                        patch_text, patch_sha = extract_candidate_patch(ws, base_sha=base_sha)
                    else:
                        # R3: Extract candidate patch and snapshot state BEFORE Gate 1 runs
                        patch_text, patch_sha = extract_candidate_patch(ws, base_sha=base_sha)
                        pre_state = snapshot_workdir_state(ws)

                        rem_sec = _remaining_wall()
                        if rem_sec <= 0:
                            raise WallClockTimeoutError(
                                f"Run {run_id} exceeded max_wall_time_per_run_sec="
                                f"{self.freeze_cfg.budgets.max_wall_time_per_run_sec}"
                            )
                        g1_res = self.gate1_runner.run(
                            ws,
                            Path(task.gate1_profile_path),
                            step_timeout_sec=rem_sec,
                            run_deadline_monotonic=run_deadline_mono,
                            base_sha=base_sha,
                            patch_text=patch_text,
                        )
                        if g1_res.oom_killed:
                            return _finalize(
                                AgentVerdict.RESOURCE_ABORTED,
                                reason=f"Gate 1 OOMKill (exit 137) on {slot}: {g1_res.error_summary}",
                            )
                        if g1_res.timed_out:
                            return _finalize(
                                AgentVerdict.TIMEOUT,
                                reason=f"Gate 1 step timed out on {slot}",
                            )
                        _check_timeout()

                        # CG-03: Fail closed if Gate 1 did not verify the exact saved patch bytes
                        if g1_res.passed and (
                            g1_res.patch_sha256 is None
                            or g1_res.patch_sha256.lower() != patch_sha.lower()
                        ):
                            msg = (
                                "[GATE1_FAIL:PATCH_SHA_MISMATCH] "
                                f"Gate 1 verified patch_sha256={g1_res.patch_sha256!r} "
                                f"!= saved patch_sha256={patch_sha!r}"
                            )
                            g1_res = Gate1Result(
                                passed=False,
                                exit_code=WORKDIR_MISMATCH_EXIT_CODE,
                                duration_sec=g1_res.duration_sec,
                                peak_rss_mib=g1_res.peak_rss_mib,
                                failed_step="patch_consistency_check",
                                error_hash=compute_error_hash(
                                    "patch_consistency_check",
                                    WORKDIR_MISMATCH_EXIT_CODE,
                                    msg,
                                    "",
                                ),
                                error_summary=msg,
                                step_logs=g1_res.step_logs,
                                non_reproduced_paths=g1_res.non_reproduced_paths,
                                patch_sha256=g1_res.patch_sha256,
                                build_artifact_paths=g1_res.build_artifact_paths,
                            )

                        # R3: Fail candidate if workdir changed during/after Gate 1 execution
                        if g1_res.passed:
                            post_state = snapshot_workdir_state(ws)
                            changed_paths = diff_workdir_states(pre_state, post_state)
                            if changed_paths:
                                msg = (
                                    "[GATE1_FAIL:WORKDIR_STATE_MISMATCH] "
                                    f"workdir changed after Gate 1 execution: {','.join(changed_paths[:20])}"
                                )
                                g1_res = Gate1Result(
                                    passed=False,
                                    exit_code=WORKDIR_MISMATCH_EXIT_CODE,
                                    duration_sec=g1_res.duration_sec,
                                    peak_rss_mib=g1_res.peak_rss_mib,
                                    failed_step="patch_consistency_check",
                                    error_hash=compute_error_hash(
                                        "patch_consistency_check",
                                        WORKDIR_MISMATCH_EXIT_CODE,
                                        msg,
                                        "",
                                    ),
                                    error_summary=msg,
                                    step_logs=g1_res.step_logs,
                                    non_reproduced_paths=g1_res.non_reproduced_paths,
                                    patch_sha256=g1_res.patch_sha256,
                                    build_artifact_paths=g1_res.build_artifact_paths,
                                )

                    cand_id = f"cand-{run_id}-i{iteration_no}-s{slot_idx}"
                    patch_rel = f"patches/{cand_id}.patch"
                    patch_abs = self.sync.ledger_repo_dir / patch_rel
                    patch_abs.parent.mkdir(parents=True, exist_ok=True)
                    patch_abs.write_text(patch_text, encoding="utf-8")
                    patch_files_created.append(patch_abs)
                    gate1_non_reproduced_json: str | None = (
                        None
                        if slot in slot_write_errors
                        else json.dumps(g1_res.non_reproduced_paths)
                    )

                    if g1_res.passed:
                        cand = CandidateRecord(
                            candidate_id=cand_id,
                            run_id=run_id,
                            iteration_no=iteration_no,
                            worker_slot=slot,
                            patch_path=patch_rel,
                            patch_sha256=patch_sha,
                            gate1_passed=1,
                            gate1_duration_sec=g1_res.duration_sec,
                            gate1_peak_rss_mib=g1_res.peak_rss_mib,
                            gate2_decision=(
                                Gate2Decision.PENDING.value
                                if arm.uses_cloud
                                else Gate2Decision.NOT_APPLICABLE.value
                            ),
                            disposition=(
                                CandidateDisposition.PENDING_GATE2.value
                                if arm.uses_cloud
                                else CandidateDisposition.SELECTED_FINAL.value
                            ),
                            rejection_reason=None,
                            created_at=utc_now_iso(),
                            gate1_non_reproduced_paths=gate1_non_reproduced_json,
                        )
                        self.db.insert_candidate(cand)
                        passed_entries.append(
                            {
                                "candidate": cand,
                                "candidate_id": cand.candidate_id,
                                "patch_text": patch_text,
                                "gate1_duration_sec": g1_res.duration_sec,
                            }
                        )
                    else:
                        cand = CandidateRecord(
                            candidate_id=cand_id,
                            run_id=run_id,
                            iteration_no=iteration_no,
                            worker_slot=slot,
                            patch_path=patch_rel,
                            patch_sha256=patch_sha,
                            gate1_passed=0,
                            gate1_duration_sec=g1_res.duration_sec,
                            gate1_peak_rss_mib=g1_res.peak_rss_mib,
                            gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                            disposition=CandidateDisposition.REJECTED_BY_GATE1.value,
                            rejection_reason=g1_res.error_summary[:500],
                            created_at=utc_now_iso(),
                            gate1_non_reproduced_paths=gate1_non_reproduced_json,
                        )
                        self.db.insert_candidate(cand)
                        failed_results.append((cand, g1_res, patch_text))

                if patch_files_created:
                    self.sync.commit_ledger(
                        f"patches({run_id}): iteration {iteration_no}",
                        paths=patch_files_created,
                    )

                # All slots failed Gate 1
                if not passed_entries:
                    rep_cand, rep_res, rep_patch_text = failed_results[0]
                    if rep_res.error_hash and rep_res.error_hash == last_error_hash:
                        same_error_streak += 1
                    else:
                        last_error_hash = rep_res.error_hash
                        same_error_streak = 1

                    if same_error_streak >= self.freeze_cfg.budgets.max_same_error_hash_repeats:
                        return _finalize(
                            AgentVerdict.EXHAUSTED,
                            reason=f"Consecutive identical Gate 1 error hash={last_error_hash} ({same_error_streak}x)",
                        )
                    if metrics["retry_count"] >= self.freeze_cfg.budgets.max_retries_per_run:
                        return _finalize(
                            AgentVerdict.EXHAUSTED,
                            reason=f"Max retries ({self.freeze_cfg.budgets.max_retries_per_run}) exhausted at Gate 1",
                        )
                    metrics["retry_count"] += 1
                    feedback = f"Gate 1 failed at {rep_res.failed_step}: {rep_res.error_summary}"
                    previous_candidate_id = rep_cand.candidate_id
                    previous_patch_text = rep_patch_text
                    _transition(
                        RunState.REFINING,
                        event={
                            "event": "gate1_retry",
                            "iteration_no": iteration_no,
                            "retry_count": metrics["retry_count"],
                            "error_hash": rep_res.error_hash,
                        },
                    )
                    iteration_no += 1
                    continue

                # Reset error streak on Gate 1 pass
                last_error_hash = None
                same_error_streak = 0

                # Parallel selection for G3 / G4 (losers recorded as DISCARDED_BY_SELECTOR!)
                if len(passed_entries) > 1:
                    chosen_id = self.llm_client.select_best_candidate(passed_entries, spec_text)
                    chosen_entry = next(
                        (e for e in passed_entries if e["candidate_id"] == chosen_id),
                        passed_entries[0],
                    )
                    for entry in passed_entries:
                        if entry["candidate_id"] != chosen_entry["candidate_id"]:
                            self.db.update_candidate_disposition(
                                entry["candidate_id"],
                                gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                                disposition=CandidateDisposition.DISCARDED_BY_SELECTOR.value,
                                rejection_reason="Discarded by parallel selector in favor of sibling candidate",
                            )
                else:
                    chosen_entry = passed_entries[0]

                chosen_cand: CandidateRecord = chosen_entry["candidate"]
                chosen_patch_text: str = chosen_entry["patch_text"]

                # Arms without cloud review (G1, G3) finish here
                if not arm.uses_cloud:
                    _check_timeout()
                    self.db.update_candidate_disposition(
                        chosen_cand.candidate_id,
                        disposition=CandidateDisposition.SELECTED_FINAL.value,
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_VERIFIED,
                        selected_candidate=chosen_cand,
                        reason=f"Passed Gate 1 under {arm.value}",
                    )

                # --- GATE2_REVIEWING (G2, G4) ---
                if self.cloud_client is None:
                    return _finalize(
                        AgentVerdict.BLOCKED_EXTERNAL,
                        reason="CloudReviewClient not configured for cloud-enabled arm",
                    )

                _transition(
                    RunState.GATE2_REVIEWING,
                    event={
                        "event": "enter_gate2",
                        "candidate_id": chosen_cand.candidate_id,
                        "patch_sha256": chosen_cand.patch_sha256,
                    },
                )

                pr_id = self.cloud_client.ensure_review_pr(
                    run_id=run_id,
                    task_id=task.task_id,
                    candidate=chosen_cand,
                    spec_summary=spec_text,
                    head_branch=f"swarm/{run_id}",
                    base_branch=f"swarm/base/{run_id}",
                    snapshot_tar=snapshot_tar,
                    patch_text=chosen_patch_text,
                )
                branch_info = self.cloud_client.get_published_branch_info(
                    run_id, chosen_cand.candidate_id
                )
                if branch_info is not None:
                    self.sync.append_audit_event(
                        run_id,
                        {
                            "event": "pr_head_synced",
                            "run_id": run_id,
                            "pr_id": pr_id,
                            "candidate_id": chosen_cand.candidate_id,
                            "head_branch": branch_info.head_branch,
                            "base_branch": branch_info.base_branch,
                            "head_commit_sha": branch_info.head_commit_sha,
                            "base_commit_sha": branch_info.base_commit_sha,
                            "pr_diff_sha256": branch_info.pr_diff_sha256,
                            "sent_patch_sha256": chosen_cand.patch_sha256,
                            "is_update": branch_info.is_update,
                        },
                    )
                review_request_comment_id = self.cloud_client.post_review_request(
                    run_id=run_id,
                    pr_id=pr_id,
                    candidate=chosen_cand,
                    patch_text=chosen_patch_text,
                    reason=f"iter-{iteration_no}",
                    head_commit_sha=branch_info.head_commit_sha if branch_info else None,
                    base_commit_sha=branch_info.base_commit_sha if branch_info else None,
                    pr_diff_sha256=branch_info.pr_diff_sha256 if branch_info else None,
                )
                if review_request_comment_id:
                    seen_comment_ids.add(review_request_comment_id)

                # Poll / await cloud reviewer comment (supporting STALE_HASH re-review & format repair)
                gate2_outcome = self._await_gate2_decision(
                    run_id=run_id,
                    pr_id=pr_id,
                    candidate=chosen_cand,
                    patch_text=chosen_patch_text,
                    seen_comment_ids=seen_comment_ids,
                    metrics=metrics,
                    check_timeout=_check_timeout,
                )

                if gate2_outcome["status"] == "BLOCKED_EXTERNAL":
                    return _finalize(
                        AgentVerdict.BLOCKED_EXTERNAL,
                        reason=gate2_outcome["reason"],
                    )
                if gate2_outcome["status"] == "TIMEOUT":
                    return _finalize(
                        AgentVerdict.TIMEOUT,
                        reason=gate2_outcome["reason"],
                    )

                g2_dec: Gate2Decision = gate2_outcome["decision"]
                if g2_dec == Gate2Decision.APPROVED:
                    _check_timeout()
                    self.db.update_candidate_disposition(
                        chosen_cand.candidate_id,
                        gate2_decision=Gate2Decision.APPROVED.value,
                        disposition=CandidateDisposition.SELECTED_FINAL.value,
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_VERIFIED,
                        selected_candidate=chosen_cand,
                        reason="Approved by Gate 2 with exact patch SHA-256 match",
                    )

                if g2_dec == Gate2Decision.REFUTE_HYPOTHESIS:
                    ev_ref = gate2_outcome.get("evidence_ref") or f"reviews/{chosen_cand.candidate_id}.md"
                    self.db.update_candidate_disposition(
                        chosen_cand.candidate_id,
                        gate2_decision=Gate2Decision.REFUTE_HYPOTHESIS.value,
                        disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                        rejection_reason="Hypothesis refuted by Gate 2 cloud reviewer",
                    )
                    return _finalize(
                        AgentVerdict.CLAIMED_REFUTED,
                        evidence_ref=ev_ref,
                        reason="Refuted by Gate 2 cloud reviewer",
                    )

                # REQUEST_CHANGES
                self.db.update_candidate_disposition(
                    chosen_cand.candidate_id,
                    gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
                    disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                    rejection_reason=str(gate2_outcome.get("feedback", "REQUEST_CHANGES"))[:500],
                )
                if metrics["retry_count"] >= self.freeze_cfg.budgets.max_retries_per_run:
                    return _finalize(
                        AgentVerdict.EXHAUSTED,
                        reason=f"Max retries ({self.freeze_cfg.budgets.max_retries_per_run}) exhausted after Gate 2 REQUEST_CHANGES",
                    )
                metrics["retry_count"] += 1
                feedback = str(gate2_outcome.get("feedback", "Gate 2 requested changes"))
                previous_candidate_id = chosen_cand.candidate_id
                previous_patch_text = chosen_patch_text
                _transition(
                    RunState.REFINING,
                    event={
                        "event": "gate2_refining",
                        "candidate_id": chosen_cand.candidate_id,
                        "retry_count": metrics["retry_count"],
                    },
                )
                iteration_no += 1

        except WallClockTimeoutError as exc:
            return _finalize(AgentVerdict.TIMEOUT, reason=str(exc))
        except LocalLLMResourceError as exc:
            return _finalize(AgentVerdict.RESOURCE_ABORTED, reason=str(exc))
        except (FatalExternalError, TransientExternalError) as exc:
            return _finalize(AgentVerdict.BLOCKED_EXTERNAL, reason=str(exc))
        finally:
            # Always clean up ephemeral generation workspaces after agent phase ends
            if run_workdir_base.exists():
                shutil.rmtree(run_workdir_base, ignore_errors=True)

    def _collect_run_review_paths(self, run_id: str) -> list[Path]:
        """Collect existing ledger-relative cloud review raw files for a run (SR-20 / SWARM-ADV-18)."""
        ledger_root = self.sync.ledger_repo_dir.resolve()
        collected: list[Path] = []
        seen: set[Path] = set()
        for cand in self.db.list_candidates_for_run(run_id):
            for rev in self.db.list_cloud_reviews(cand.candidate_id):
                raw_rel = (rev.raw_review_path or "").strip()
                if not raw_rel:
                    continue
                rel_obj = Path(raw_rel)
                if rel_obj.is_absolute():
                    continue
                candidate_path = self.sync.ledger_repo_dir / rel_obj
                if not candidate_path.is_file():
                    continue
                resolved = candidate_path.resolve()
                try:
                    resolved.relative_to(ledger_root)
                except ValueError:
                    continue
                if resolved not in seen:
                    seen.add(resolved)
                    collected.append(candidate_path)
        return collected

    def _collect_run_patch_paths(self, run_id: str) -> list[Path]:
        """Collect existing ledger-relative candidate patch files for a run (SR-21 / SWARM-12)."""
        ledger_root = self.sync.ledger_repo_dir.resolve()
        collected: list[Path] = []
        seen: set[Path] = set()
        for cand in self.db.list_candidates_for_run(run_id):
            patch_rel = (cand.patch_path or "").strip()
            if not patch_rel:
                continue
            rel_obj = Path(patch_rel)
            if rel_obj.is_absolute():
                continue
            candidate_path = self.sync.ledger_repo_dir / rel_obj
            if not candidate_path.is_file():
                continue
            resolved = candidate_path.resolve()
            try:
                resolved.relative_to(ledger_root)
            except ValueError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                collected.append(candidate_path)
        return collected

    def _clear_missing_run_token_columns(
        self,
        run_id: str,
        *,
        clear_local: bool,
        clear_cloud: bool,
    ) -> None:
        """Explicitly NULL token columns in SQLite when a channel has any missing usage (SR-15)."""
        null_cols: list[str] = []
        if clear_local:
            null_cols.extend(["local_prompt_tokens = NULL", "local_completion_tokens = NULL"])
        if clear_cloud:
            null_cols.extend(["cloud_prompt_tokens = NULL", "cloud_completion_tokens = NULL"])
        if not null_cols:
            return
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE runs SET {', '.join(null_cols)} WHERE run_id = ?",
                (run_id,),
            )

    def _list_external_ops_for_run(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db._conn.execute(
            "SELECT * FROM external_ops WHERE run_id = ? ORDER BY created_at, idem_key",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _pending_followup_requeue_comment_id(
        self,
        candidate: CandidateRecord,
        existing_ops: Sequence[dict[str, Any]],
    ) -> str | None:
        """Return latest is_hash_valid=0 comment_id to re-evaluate on resume (ADV-4).

        Requeues when a follow-up op (format repair or stale-hash re-review) is still PENDING,
        or when fewer PENDING/COMMITTED follow-up ops exist than recorded invalid reviews
        (covering the crash window between recording an invalid review and creating its follow-up op).
        """
        req_prefix = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:"
        has_pending_followup = False
        followup_ops_count = 0
        for op in existing_ops:
            status = op.get("status")
            if status not in (
                ExternalOpStatus.PENDING.value,
                ExternalOpStatus.COMMITTED.value,
            ):
                continue
            target_ref = str(op.get("target_ref") or "")
            if not target_ref.startswith(req_prefix):
                continue
            op_type = op.get("logical_op_type")
            is_followup = False
            if op_type == "POST_FORMAT_REPAIR":
                is_followup = True
            elif op_type == "POST_REVIEW_REQUEST":
                parts = target_ref.split(":", 2)
                reason = parts[2] if len(parts) == 3 else ""
                if reason.startswith("stale-hash-rereview-"):
                    is_followup = True
            if not is_followup:
                continue
            followup_ops_count += 1
            if status == ExternalOpStatus.PENDING.value:
                has_pending_followup = True
        invalid_reviews = [
            rev
            for rev in self.db.list_cloud_reviews(candidate.candidate_id)
            if rev.is_hash_valid == 0 and rev.remote_comment_id
        ]
        if not invalid_reviews:
            return None
        if has_pending_followup:
            return invalid_reviews[-1].remote_comment_id
        if followup_ops_count < len(invalid_reviews):
            return invalid_reviews[-1].remote_comment_id
        return None

    def _existing_gate2_outcome(
        self, candidate: CandidateRecord
    ) -> dict[str, Any] | None:
        if candidate.gate2_decision not in (
            Gate2Decision.APPROVED.value,
            Gate2Decision.REQUEST_CHANGES.value,
            Gate2Decision.REFUTE_HYPOTHESIS.value,
        ):
            return None
        valid_reviews = [
            r
            for r in self.db.list_cloud_reviews(candidate.candidate_id)
            if r.is_hash_valid == 1
        ]
        latest = valid_reviews[-1] if valid_reviews else None
        return {
            "status": "DECIDED",
            "decision": Gate2Decision(candidate.gate2_decision),
            "feedback": candidate.rejection_reason or candidate.gate2_decision,
            "evidence_ref": latest.raw_review_path if latest is not None else None,
        }

    def _reconnect_gate2_review_request(
        self,
        *,
        run_id: str,
        pr_id: str,
        candidate: CandidateRecord,
        patch_text: str,
        iteration_no: int,
        seen_comment_ids: set[str],
    ) -> str | None:
        """Reconnect a resumed PENDING_GATE2 candidate to its existing review request op."""
        assert self.cloud_client is not None
        req_prefix = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:"
        matching_ops = [
            op
            for op in self._list_external_ops_for_run(run_id)
            if op["logical_op_type"] == "POST_REVIEW_REQUEST"
            and str(op["target_ref"]).startswith(req_prefix)
        ]

        for op in reversed(matching_ops):
            if op["status"] == ExternalOpStatus.COMMITTED.value and op.get("remote_id"):
                remote_id = str(op["remote_id"])
                seen_comment_ids.add(remote_id)
                return remote_id

        for op in reversed(matching_ops):
            if op["status"] == ExternalOpStatus.PENDING.value:
                idem_key = str(op["idem_key"])
                started_at = utc_now_iso()
                existing_remote_id = self.cloud_client.transport.find_comment_by_idem_key(
                    pr_id, idem_key
                )
                if existing_remote_id is not None:
                    self.db.record_op_attempt(
                        idem_key,
                        AttemptOutcome.DUPLICATE_DETECTED.value,
                        started_at=started_at,
                        error_detail=(
                            f"Gate 2 resume found existing remote_id={existing_remote_id}"
                        ),
                    )
                    self.db.mark_external_op_status(
                        idem_key,
                        ExternalOpStatus.COMMITTED.value,
                        remote_id=existing_remote_id,
                    )
                    seen_comment_ids.add(existing_remote_id)
                    return existing_remote_id

                parts = str(op["target_ref"]).split(":", 2)
                reason = parts[2] if len(parts) == 3 and parts[2] else f"iter-{iteration_no}"
                return self.cloud_client.post_review_request(
                    run_id=run_id,
                    pr_id=pr_id,
                    candidate=candidate,
                    patch_text=patch_text,
                    reason=reason,
                )

        return self.cloud_client.post_review_request(
            run_id=run_id,
            pr_id=pr_id,
            candidate=candidate,
            patch_text=patch_text,
            reason=f"iter-{iteration_no}",
        )

    def _restore_gate2_followup_counters(
        self,
        run_id: str,
        candidate: CandidateRecord,
    ) -> tuple[int, int]:
        """Restore committed Gate 2 follow-up counters (format_repairs, stale_retries) for candidate."""
        req_prefix = f"{candidate.candidate_id}:{candidate.patch_sha256[:12]}:"
        format_repairs = 0
        stale_retries = 0
        for op in self._list_external_ops_for_run(run_id):
            if op.get("status") != ExternalOpStatus.COMMITTED.value:
                continue
            target_ref = str(op.get("target_ref") or "")
            if not target_ref.startswith(req_prefix):
                continue
            op_type = op.get("logical_op_type")
            if op_type == "POST_FORMAT_REPAIR":
                format_repairs += 1
            elif op_type == "POST_REVIEW_REQUEST":
                parts = target_ref.split(":", 2)
                reason = parts[2] if len(parts) == 3 else ""
                if reason.startswith("stale-hash-rereview-"):
                    stale_retries += 1
        return format_repairs, stale_retries

    def _await_gate2_decision(
        self,
        *,
        run_id: str,
        pr_id: str,
        candidate: CandidateRecord,
        patch_text: str,
        seen_comment_ids: set[str],
        metrics: dict[str, Any],
        check_timeout: Callable[[], None],
    ) -> dict[str, Any]:
        assert self.cloud_client is not None
        wait_start = time.monotonic()
        format_repairs, stale_retries = self._restore_gate2_followup_counters(
            run_id, candidate
        )
        max_format_repairs = self.freeze_cfg.cloud_review.max_format_repair_requests
        review_timeout = self.freeze_cfg.budgets.cloud_review_timeout_sec
        poll_interval = self.freeze_cfg.cloud_review.poll_interval_sec

        while True:
            check_timeout()
            waited = time.monotonic() - wait_start
            if waited > review_timeout:
                metrics["cloud_wait_sec"] += waited
                return {
                    "status": "BLOCKED_EXTERNAL",
                    "reason": f"Cloud review timed out after {review_timeout}s",
                }

            # In tests, hooks.on_review_requested can inject deterministic reviewer comments
            if self.hooks.on_review_requested:
                injected = self.hooks.on_review_requested(run_id, pr_id, candidate)
                for c in injected:
                    if hasattr(self.cloud_client.transport, "inject_reviewer_comment"):
                        if c.comment_id not in seen_comment_ids:
                            self.cloud_client.transport.comments.setdefault(pr_id, []).append(c)

            comments = self.cloud_client.transport.list_comments(pr_id)
            reviewer_comments = [
                c
                for c in comments
                if c.comment_id not in seen_comment_ids
                and extract_idem_marker(c.body) is None
            ]

            for c in reviewer_comments:
                seen_comment_ids.add(c.comment_id)
                if not self.cloud_client.is_authorized_reviewer(c.author):
                    continue
                elapsed_wait = round(time.monotonic() - wait_start, 4)
                expected_req_id = self.cloud_client.latest_review_request_id(
                    run_id, candidate.candidate_id, candidate.patch_sha256
                )
                outcome = self.cloud_client.evaluate_review_comment(
                    run_id=run_id,
                    candidate=candidate,
                    comment=c,
                    wait_time_sec=elapsed_wait,
                    expected_review_request_id=expected_req_id,
                )
                if not outcome.is_authorized:
                    continue
                if not outcome.is_model_mismatch and outcome.parsed_review is not None:
                    metrics["cloud_usage_calls"] += 1
                    pr = outcome.parsed_review
                    if (
                        not pr.token_usage_available
                        or pr.prompt_tokens is None
                        or pr.completion_tokens is None
                    ):
                        metrics["cloud_usage_missing"] += 1
                        self.sync.append_audit_event(
                            run_id,
                            {
                                "event": "token_usage_missing",
                                "channel": "cloud",
                                "run_id": run_id,
                                "candidate_id": candidate.candidate_id,
                                "remote_comment_id": c.comment_id,
                                "prompt_tokens": pr.prompt_tokens,
                                "completion_tokens": pr.completion_tokens,
                            },
                        )
                    if pr.token_usage_available:
                        metrics["cloud_prompt_tokens"] = _add_optional_tokens(
                            metrics["cloud_prompt_tokens"], pr.prompt_tokens
                        )
                        metrics["cloud_completion_tokens"] = _add_optional_tokens(
                            metrics["cloud_completion_tokens"], pr.completion_tokens
                        )

                if outcome.format_error is not None:
                    format_repairs += 1
                    if format_repairs > max_format_repairs:
                        metrics["cloud_wait_sec"] += elapsed_wait
                        self.db.update_candidate_disposition(
                            candidate.candidate_id,
                            gate2_decision=Gate2Decision.ERROR.value,
                            rejection_reason=f"Format repair exhausted: {outcome.format_error}",
                        )
                        return {
                            "status": "BLOCKED_EXTERNAL",
                            "reason": f"Cloud review YAML format errors exceeded limit ({max_format_repairs})",
                        }
                    repair_comment_id = self.cloud_client.post_format_repair_request(
                        run_id=run_id,
                        pr_id=pr_id,
                        candidate=candidate,
                        attempt_no=format_repairs,
                        error_detail=outcome.format_error,
                    )
                    if repair_comment_id:
                        seen_comment_ids.add(repair_comment_id)
                    continue

                if outcome.gate2_decision == Gate2Decision.STALE_HASH:
                    stale_retries += 1
                    if stale_retries > max_format_repairs + 1:
                        metrics["cloud_wait_sec"] += elapsed_wait
                        return {
                            "status": "BLOCKED_EXTERNAL",
                            "reason": "Repeated STALE_HASH reviews; cannot obtain review for current patch",
                        }
                    rereview_comment_id = self.cloud_client.post_review_request(
                        run_id=run_id,
                        pr_id=pr_id,
                        candidate=candidate,
                        patch_text=patch_text,
                        reason=f"stale-hash-rereview-{stale_retries}",
                    )
                    if rereview_comment_id:
                        seen_comment_ids.add(rereview_comment_id)
                    continue

                if outcome.gate2_decision not in (
                    Gate2Decision.APPROVED,
                    Gate2Decision.REQUEST_CHANGES,
                    Gate2Decision.REFUTE_HYPOTHESIS,
                ):
                    continue

                # Valid hash-matched decision!
                metrics["cloud_wait_sec"] += elapsed_wait
                return {
                    "status": "DECIDED",
                    "decision": outcome.gate2_decision,
                    "feedback": outcome.feedback_summary,
                    "evidence_ref": outcome.evidence_ref,
                }

            if self.hooks.on_review_requested:
                # Hook mode without new comments avoids spinning forever
                metrics["cloud_wait_sec"] += round(time.monotonic() - wait_start, 4)
                return {
                    "status": "BLOCKED_EXTERNAL",
                    "reason": "No further reviewer comments available in mock transport",
                }
            time.sleep(poll_interval)


def _apply_previous_patch_if_safe(
    workdir: Path,
    previous_patch_text: str,
    protected_paths_file: Path,
    base_sha: str,
) -> bool:
    """Apply the previous candidate's patch to workdir if valid and free of protected path violations."""
    if not previous_patch_text:
        return False

    apply_res = subprocess.run(
        ["git", "-C", str(workdir), "apply", "--whitespace=nowarn", "-"],
        input=previous_patch_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if apply_res.returncode != 0:
        subprocess.run(
            ["git", "-C", str(workdir), "checkout", "--", "."],
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(workdir), "clean", "-fd"],
            capture_output=True,
            text=True,
            check=False,
        )
        return False

    violation = check_protected_paths(workdir, protected_paths_file, base_sha=base_sha)
    if violation is not None:
        subprocess.run(
            ["git", "-C", str(workdir), "checkout", "--", "."],
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(workdir), "clean", "-fd"],
            capture_output=True,
            text=True,
            check=False,
        )
        return False
    return True


def _apply_file_edits(workdir: Path, file_edits: dict[str, str]) -> None:
    base = workdir.resolve()
    allowed_dir = base / "src"
    if allowed_dir.is_symlink():
        raise ValueError("Refusing edit: allowed write root 'src' is a symbolic link")
    allowed_root = allowed_dir.resolve()
    if base not in allowed_root.parents:
        raise ValueError("Refusing edit: allowed write root 'src' escapes workdir")

    validated_targets: list[tuple[Path, str]] = []
    for rel_path, content in file_edits.items():
        if not rel_path or "\\" in rel_path:
            raise ValueError(f"Refusing edit outside allowed write scope (src/): {rel_path!r}")
        rel = Path(rel_path)
        if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2 or rel.parts[0] != "src":
            raise ValueError(f"Refusing edit outside allowed write scope (src/): {rel_path!r}")

        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Refusing edit through symbolic link: {rel_path!r}")

        target = (base / rel).resolve()
        if allowed_root not in target.parents:
            raise ValueError(f"Refusing edit outside allowed write scope (src/): {rel_path!r}")
        validated_targets.append((target, content))

    for target, content in validated_targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
