#!/usr/bin/env python3
"""4-Arm Comparison Report Generator (EXPERIMENT_PROTOCOL.md Section 4 & Step 5, CG-06 G1-G5).

Strictly separates 'calibration' (Stage A) and 'evaluation' (Stage B) splits,
filters to completed runs matching the target freeze manifest hash, separates
missing/incomplete/operational-failure runs, restricts error rates to
independently evaluated candidates, distinguishes NULL token measurements from
observed zero, and reports gpu_occupancy_sec as slot-seconds (スロット秒).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from orchestrator.db import SwarmDB
from orchestrator.models import AgentVerdict, Arm, CandidateDisposition, RunState

FN_ELIGIBLE_DISPOSITIONS = frozenset(
    {
        CandidateDisposition.REJECTED_BY_GATE2.value,
        CandidateDisposition.DISCARDED_BY_SELECTOR.value,
    }
)

COMPLETED_RUN_STATES = frozenset(
    {
        RunState.COMPLETED_AGENT_PHASE.value,
        RunState.EVALUATED.value,
    }
)

OPERATIONAL_FAILURE_VERDICTS = frozenset(
    v.value for v in AgentVerdict if v.is_operational_failure
)

DEFAULT_PLANNED_RUNS_PER_ARM: dict[str, int] = {
    "evaluation": 6,
    "calibration": 2,
}

METRIC_DEFINITIONS: dict[str, str] = {
    "independent_pass_rate": (
        "Completion / Independent Pass Rate = independent PASS runs / planned runs per arm "
        "(default 6 per arm for evaluation split; never divided only by executed runs)."
    ),
    "false_acceptance_rate": (
        "誤受理率 (False Acceptance Rate) = independent FAIL / independently evaluated accepted "
        "(CLAIMED_VERIFIED) runs. Unevaluated accepted runs are excluded from numerator and "
        "denominator and tracked separately in evaluation coverage. Distinct from classical FPR."
    ),
    "excessive_rejection_rate_candidate": (
        "過剰棄却率 (Excessive Rejection Rate, candidate-level) = independent PASS / independently "
        "evaluated eligible rejected candidates (Gate 1 passed and REJECTED_BY_GATE2 or "
        "DISCARDED_BY_SELECTOR, regardless of run verdict; ABORTED_OPERATIONAL candidates are "
        "excluded uniformly across G2/G4 and tracked separately in additive operational_failure_* "
        "fields per SR-19). Unevaluated candidates are excluded from numerator and denominator and "
        "tracked separately in evaluation coverage. Distinct from classical FNR."
    ),
    "lost_solution_run_rate": (
        "失われた解ラン率 (Lost-Solution Run Rate, conditional primary metric per SR-23) = "
        "non-operational-failure completed runs that had an independently PASSing eligible "
        "rejected candidate (REJECTED_BY_GATE2 or DISCARDED_BY_SELECTOR; excluding "
        "ABORTED_OPERATIONAL per SR-19) AND did NOT achieve an independent PASS on their final "
        "selected candidate (either no selection or final selected candidate independently FAILed) "
        "/ lost_solution_run_denominator (completed_runs - operational_failure_count). "
        "Operational-failure runs (EXHAUSTED, TIMEOUT, RESOURCE_ABORTED, BLOCKED_EXTERNAL) are "
        "excluded from both numerator and denominator; when the denominator is 0 the rate is "
        "None (N/A in Markdown, never 0.0). Because this primary metric is conditional on "
        "non-operational-failure runs, arm superiority MUST NOT be claimed from this metric alone "
        "and must be interpreted together with auxiliary_metrics. Candidate-level quality FN "
        "(excessive_rejection_rate_candidate) remains unchanged per CG-06."
    ),
    "auxiliary_metrics": (
        "補助指標 (Auxiliary Metrics, per-arm dict per SR-23) reported alongside the conditional "
        "primary metric: operational_failure_run_count, operational_failure_breakdown, "
        "gate1_passed_candidate_count, evaluated_candidate_count, unevaluated_candidate_count, "
        "known_pass_candidate_count, independent_pass_rate_planned, "
        "independent_pass_rate_completed, operational_failure_rate_planned, "
        "operational_failure_rate_completed, and legacy all-completed sensitivity values "
        "(lost_solution_run_count_all_completed, lost_solution_run_rate_all_completed)."
    ),
    "lost_solution_run_rate_all_completed": (
        "旧ベース失われた解ラン率 (Legacy All-Completed Lost-Solution Run Rate, sensitivity "
        "auxiliary metric per SR-23) = all completed runs (including operational-failure runs "
        "such as EXHAUSTED) that had an independently PASSing eligible rejected candidate and "
        "did NOT achieve an independent PASS on their final selected candidate / completed runs. "
        "Reported separately in auxiliary_metrics and distinct from the primary conditional "
        "lost_solution_run_rate."
    ),
    "slot_request_sec_total": (
        "スロット秒 (Slot-Seconds; stored in gpu_occupancy_sec) = sum of per-slot inference "
        "request elapsed seconds across parallel slots; NOT physical GPU utilization."
    ),
}


def _summarize_optional_int(
    values: list[int | None],
    not_applicable_count: int = 0,
) -> dict[str, Any]:
    """Summarize integer measurements while keeping missing (None) and N/A distinct from observed 0."""
    if not_applicable_count < 0:
        raise ValueError("not_applicable_count must be >= 0")
    denom = len(values)
    observed = [v for v in values if v is not None]
    obs_count = len(observed)
    miss_count = denom - obs_count
    return {
        "total": sum(observed) if obs_count > 0 else None,
        "mean": round(sum(observed) / obs_count, 4) if obs_count > 0 else None,
        "observed_count": obs_count,
        "missing_count": miss_count,
        "not_applicable_count": not_applicable_count,
        "denominator": denom,
        "coverage": round(obs_count / denom, 4) if denom > 0 else None,
    }


def compute_split_report(
    db: SwarmDB,
    split: str,
    *,
    freeze_sha256: str | None = None,
    planned_runs_per_arm: int | None = None,
) -> dict[str, Any]:
    tasks = {t.task_id: t for t in db.list_tasks(split=split)}
    split_runs = [r for r in db.list_runs() if r.task_id in tasks]
    evals_by_cand = {e.candidate_id: e for e in db.list_independent_evaluations()}

    # G3: Determine and enforce target freeze manifest hash
    observed_freeze_hashes = sorted({r.experiment_freeze_sha256 for r in split_runs})
    if freeze_sha256 is not None:
        target_freeze_sha256: str | None = freeze_sha256
    elif len(observed_freeze_hashes) > 1:
        raise ValueError(
            f"Multiple experiment_freeze_sha256 values found in split {split!r}: "
            f"{observed_freeze_hashes}. Specify freeze_sha256 explicitly to prevent mixing versions."
        )
    elif len(observed_freeze_hashes) == 1:
        target_freeze_sha256 = observed_freeze_hashes[0]
    else:
        target_freeze_sha256 = None

    if planned_runs_per_arm is not None:
        if planned_runs_per_arm <= 0:
            raise ValueError("planned_runs_per_arm must be a positive integer")
        planned_per_arm = planned_runs_per_arm
    else:
        default_planned = DEFAULT_PLANNED_RUNS_PER_ARM.get(split, len(tasks))
        planned_per_arm = max(len(tasks), default_planned)

    # G3: Filter to target freeze hash and completed state; record excluded runs separately
    freeze_hash_mismatch_runs: list[dict[str, Any]] = []
    incomplete_runs: list[dict[str, Any]] = []
    eligible_runs = []
    for r in split_runs:
        if target_freeze_sha256 is not None and r.experiment_freeze_sha256 != target_freeze_sha256:
            freeze_hash_mismatch_runs.append(
                {
                    "run_id": r.run_id,
                    "task_id": r.task_id,
                    "arm": r.arm,
                    "state": r.state,
                    "experiment_freeze_sha256": r.experiment_freeze_sha256,
                }
            )
            continue
        if r.state not in COMPLETED_RUN_STATES:
            incomplete_runs.append(
                {
                    "run_id": r.run_id,
                    "task_id": r.task_id,
                    "arm": r.arm,
                    "state": r.state,
                }
            )
            continue
        eligible_runs.append(r)

    all_operational_failure_runs: list[dict[str, Any]] = []
    arms_summary: dict[str, Any] = {}

    for arm in Arm:
        arm_runs = [r for r in eligible_runs if r.arm == arm.value]
        total_runs = len(arm_runs)
        missing_run_count = max(0, planned_per_arm - total_runs)
        arm_incomplete_count = sum(1 for r in incomplete_runs if r["arm"] == arm.value)
        arm_mismatch_count = sum(1 for r in freeze_hash_mismatch_runs if r["arm"] == arm.value)

        verdict_counts = {v.value: 0 for v in AgentVerdict}
        op_failure_breakdown = {v: 0 for v in sorted(OPERATIONAL_FAILURE_VERDICTS)}
        arm_op_failure_runs: list[dict[str, Any]] = []

        independent_passes = 0
        claimed_verified_count = 0
        evaluated_accepted_count = 0
        unevaluated_accepted_count = 0
        fp_count = 0

        weighted_value_sum = 0
        rubric_scored_runs = 0

        fn_candidate_count = 0
        rejected_gate1_passed_total = 0
        evaluated_rejected_count = 0
        unevaluated_rejected_count = 0
        lost_solution_run_count = 0
        lost_solution_run_count_all_completed = 0
        op_failure_candidate_count = 0
        op_failure_aborted_candidate_count = 0
        op_failure_evaluated_pass_candidate_count = 0
        op_failure_lost_solution_run_count = 0

        gate1_passed_candidate_count = 0
        evaluated_candidate_count = 0
        unevaluated_candidate_count = 0
        known_pass_candidate_count = 0

        wall_sum = 0.0
        slot_sec_sum = 0.0
        cloud_wait_sum = 0.0
        retry_sum = 0

        local_pt_values: list[int | None] = []
        local_ct_values: list[int | None] = []
        cloud_pt_values: list[int | None] = []
        cloud_ct_values: list[int | None] = []

        for run in arm_runs:
            task = tasks[run.task_id]
            if run.agent_verdict in verdict_counts:
                verdict_counts[run.agent_verdict] += 1
            if run.agent_verdict in OPERATIONAL_FAILURE_VERDICTS:
                op_failure_breakdown[run.agent_verdict] += 1
                entry = {
                    "run_id": run.run_id,
                    "task_id": run.task_id,
                    "arm": run.arm,
                    "state": run.state,
                    "agent_verdict": run.agent_verdict,
                }
                arm_op_failure_runs.append(entry)
                all_operational_failure_runs.append(entry)

            wall_sum += run.wall_time_sec
            slot_sec_sum += run.gpu_occupancy_sec
            cloud_wait_sum += run.cloud_wait_sec
            retry_sum += run.retry_count

            local_pt_values.append(run.local_prompt_tokens)
            local_ct_values.append(run.local_completion_tokens)
            cloud_pt_values.append(run.cloud_prompt_tokens)
            cloud_ct_values.append(run.cloud_completion_tokens)

            sel_eval = (
                evals_by_cand.get(run.selected_candidate_id)
                if run.selected_candidate_id
                else None
            )
            sel_evaluated = sel_eval is not None and sel_eval.independent_verdict in ("PASS", "FAIL")
            sel_passed = sel_evaluated and sel_eval.independent_verdict == "PASS"
            sel_failed = sel_evaluated and sel_eval.independent_verdict == "FAIL"
            if sel_passed:
                independent_passes += 1

            # G1: Restrict False Acceptance Rate to independently evaluated accepted runs
            if run.agent_verdict == AgentVerdict.CLAIMED_VERIFIED.value:
                claimed_verified_count += 1
                if sel_evaluated:
                    evaluated_accepted_count += 1
                    if sel_failed:
                        fp_count += 1
                else:
                    unevaluated_accepted_count += 1

            # G4: Weighted Value tracks denominator, scored count, and missing count
            if (
                sel_eval is not None
                and sel_eval.spec_coverage_score is not None
                and sel_eval.minimality_score is not None
                and sel_eval.root_cause_score is not None
            ):
                rubric_sum = (
                    sel_eval.spec_coverage_score
                    + sel_eval.minimality_score
                    + sel_eval.root_cause_score
                )
                weighted_value_sum += task.difficulty_weight * rubric_sum
                rubric_scored_runs += 1

            # G1, G2, SR-19 & SR-23:
            # - Candidate-level quality FN applies a uniform disposition rule across all arms
            #   regardless of run verdict (CG-06), excluding ABORTED_OPERATIONAL (SR-19).
            # - Run-level primary lost_solution_run_rate excludes operational-failure runs from
            #   both numerator and denominator (SR-23 Option (a)), while preserving the legacy
            #   all-completed rule in auxiliary_metrics as a sensitivity metric.
            is_op_failure_run = run.agent_verdict in OPERATIONAL_FAILURE_VERDICTS
            run_cands = db.list_candidates_for_run(run.run_id)
            run_had_passing_rejected = False
            run_had_op_failure_passing = False
            for c in run_cands:
                cev = evals_by_cand.get(c.candidate_id)
                if c.gate1_passed == 1:
                    gate1_passed_candidate_count += 1
                if cev is not None and cev.independent_verdict in ("PASS", "FAIL"):
                    evaluated_candidate_count += 1
                    if cev.independent_verdict == "PASS":
                        known_pass_candidate_count += 1
                else:
                    unevaluated_candidate_count += 1

                if c.disposition == CandidateDisposition.ABORTED_OPERATIONAL.value:
                    op_failure_aborted_candidate_count += 1
                if is_op_failure_run and c.gate1_passed == 1:
                    op_failure_candidate_count += 1
                    if cev is not None and cev.independent_verdict == "PASS":
                        op_failure_evaluated_pass_candidate_count += 1
                        run_had_op_failure_passing = True
                if c.gate1_passed == 1 and c.disposition in FN_ELIGIBLE_DISPOSITIONS:
                    rejected_gate1_passed_total += 1
                    if cev is not None and cev.independent_verdict in ("PASS", "FAIL"):
                        evaluated_rejected_count += 1
                        if cev.independent_verdict == "PASS":
                            fn_candidate_count += 1
                            run_had_passing_rejected = True
                    else:
                        unevaluated_rejected_count += 1

            if is_op_failure_run and run_had_op_failure_passing:
                op_failure_lost_solution_run_count += 1

            final_confirmed_non_pass = (run.selected_candidate_id is None) or sel_failed
            if run_had_passing_rejected and final_confirmed_non_pass:
                lost_solution_run_count_all_completed += 1
                if not is_op_failure_run:
                    lost_solution_run_count += 1

        local_pt_summary = _summarize_optional_int(local_pt_values)
        local_ct_summary = _summarize_optional_int(local_ct_values)
        if arm.uses_cloud:
            cloud_pt_summary = _summarize_optional_int(cloud_pt_values)
            cloud_ct_summary = _summarize_optional_int(cloud_ct_values)
        else:
            cloud_pt_summary = _summarize_optional_int([], not_applicable_count=len(arm_runs))
            cloud_ct_summary = _summarize_optional_int([], not_applicable_count=len(arm_runs))

        op_failure_run_count = len(arm_op_failure_runs)
        lost_solution_run_denominator = total_runs - op_failure_run_count

        false_acceptance_rate = (
            round(fp_count / evaluated_accepted_count, 4)
            if evaluated_accepted_count > 0
            else None
        )
        excessive_rejection_rate = (
            round(fn_candidate_count / evaluated_rejected_count, 4)
            if evaluated_rejected_count > 0
            else None
        )
        lost_solution_run_rate = (
            round(lost_solution_run_count / lost_solution_run_denominator, 4)
            if lost_solution_run_denominator > 0
            else None
        )
        lost_solution_run_rate_all_completed = (
            round(lost_solution_run_count_all_completed / total_runs, 4)
            if total_runs > 0
            else None
        )
        independent_pass_rate_planned = (
            round(independent_passes / planned_per_arm, 4) if planned_per_arm else 0.0
        )
        independent_pass_rate_completed = (
            round(independent_passes / total_runs, 4) if total_runs else None
        )
        operational_failure_rate_planned = (
            round(op_failure_run_count / planned_per_arm, 4)
            if planned_per_arm > 0
            else None
        )
        operational_failure_rate_completed = (
            round(op_failure_run_count / total_runs, 4) if total_runs > 0 else None
        )

        arms_summary[arm.value] = {
            "planned_runs": planned_per_arm,
            "total_runs": total_runs,
            "completed_runs": total_runs,
            "completion_rate": round(total_runs / planned_per_arm, 4) if planned_per_arm else None,
            "missing_run_count": missing_run_count,
            "incomplete_run_count": arm_incomplete_count,
            "freeze_hash_mismatch_count": arm_mismatch_count,
            "operational_failure_count": op_failure_run_count,
            "operational_failure_breakdown": op_failure_breakdown,
            "operational_failure_candidate_count": op_failure_candidate_count,
            "operational_failure_aborted_candidate_count": op_failure_aborted_candidate_count,
            "operational_failure_evaluated_pass_candidate_count": op_failure_evaluated_pass_candidate_count,
            "operational_failure_lost_solution_run_count": op_failure_lost_solution_run_count,
            "independent_pass_count": independent_passes,
            "independent_pass_rate": independent_pass_rate_planned,
            "independent_pass_rate_completed": independent_pass_rate_completed,
            "weighted_value_total": weighted_value_sum if rubric_scored_runs > 0 else None,
            "weighted_value_mean": round(weighted_value_sum / rubric_scored_runs, 4)
            if rubric_scored_runs > 0
            else None,
            "weighted_value_scored_count": rubric_scored_runs,
            "weighted_value_denominator": total_runs,
            "weighted_value_missing_count": total_runs - rubric_scored_runs,
            "weighted_value_coverage": round(rubric_scored_runs / total_runs, 4)
            if total_runs > 0
            else None,
            "claimed_verified_count": claimed_verified_count,
            "evaluated_accepted_count": evaluated_accepted_count,
            "unevaluated_accepted_count": unevaluated_accepted_count,
            "accepted_evaluation_coverage": round(
                evaluated_accepted_count / claimed_verified_count, 4
            )
            if claimed_verified_count > 0
            else None,
            "false_acceptance_count": fp_count,
            "false_acceptance_rate": false_acceptance_rate,
            "fp_count": fp_count,
            "fpr": false_acceptance_rate,
            "rejected_gate1_passed_candidates": rejected_gate1_passed_total,
            "evaluated_eligible_rejected_count": evaluated_rejected_count,
            "unevaluated_eligible_rejected_count": unevaluated_rejected_count,
            "rejected_evaluation_coverage": round(
                evaluated_rejected_count / rejected_gate1_passed_total, 4
            )
            if rejected_gate1_passed_total > 0
            else None,
            "excessive_rejection_candidate_count": fn_candidate_count,
            "excessive_rejection_rate_candidate": excessive_rejection_rate,
            "fn_candidate_count": fn_candidate_count,
            "fnr_candidate": excessive_rejection_rate,
            "lost_solution_run_count": lost_solution_run_count,
            "lost_solution_run_denominator": lost_solution_run_denominator,
            "lost_solution_run_rate": lost_solution_run_rate,
            "fn_run_count": lost_solution_run_count,
            "fnr_run": lost_solution_run_rate,
            "auxiliary_metrics": {
                "operational_failure_run_count": op_failure_run_count,
                "operational_failure_breakdown": dict(op_failure_breakdown),
                "gate1_passed_candidate_count": gate1_passed_candidate_count,
                "evaluated_candidate_count": evaluated_candidate_count,
                "unevaluated_candidate_count": unevaluated_candidate_count,
                "known_pass_candidate_count": known_pass_candidate_count,
                "independent_pass_rate_planned": independent_pass_rate_planned,
                "independent_pass_rate_completed": independent_pass_rate_completed,
                "operational_failure_rate_planned": operational_failure_rate_planned,
                "operational_failure_rate_completed": operational_failure_rate_completed,
                "lost_solution_run_count_all_completed": lost_solution_run_count_all_completed,
                "lost_solution_run_rate_all_completed": lost_solution_run_rate_all_completed,
            },
            "verdict_breakdown": verdict_counts,
            "resources": {
                "wall_time_sec_total": round(wall_sum, 4),
                "wall_time_sec_mean": round(wall_sum / total_runs, 4) if total_runs else None,
                "slot_request_sec_total": round(slot_sec_sum, 4),
                "slot_request_sec_mean": round(slot_sec_sum / total_runs, 4) if total_runs else None,
                "gpu_occupancy_sec_total": round(slot_sec_sum, 4),
                "slot_request_sec_note": (
                    "Sum of per-slot inference request elapsed seconds (スロット秒); "
                    "not physical GPU utilization."
                ),
                "cloud_wait_sec_total": round(cloud_wait_sum, 4),
                "local_prompt_tokens_total": local_pt_summary["total"],
                "local_completion_tokens_total": local_ct_summary["total"],
                "cloud_prompt_tokens_total": cloud_pt_summary["total"],
                "cloud_completion_tokens_total": cloud_ct_summary["total"],
                "token_usage": {
                    "local_prompt_tokens": local_pt_summary,
                    "local_completion_tokens": local_ct_summary,
                    "cloud_prompt_tokens": cloud_pt_summary,
                    "cloud_completion_tokens": cloud_ct_summary,
                },
                "retry_count_total": retry_sum,
            },
        }

    return {
        "split": split,
        "target_freeze_sha256": target_freeze_sha256,
        "planned_runs_per_arm": planned_per_arm,
        "task_count": len(tasks),
        "run_count": len(eligible_runs),
        "excluded_runs": {
            "freeze_hash_mismatch": freeze_hash_mismatch_runs,
            "incomplete": incomplete_runs,
        },
        "operational_failure_runs": all_operational_failure_runs,
        "metric_definitions": dict(METRIC_DEFINITIONS),
        "arms": arms_summary,
    }


def _fmt_rate(val: float | None) -> str:
    return f"{val:.1%}" if val is not None else "N/A"


def _fmt_opt_int(val: int | None) -> str:
    return str(val) if val is not None else "NULL"


def _fmt_token_pair(prompt_summary: dict[str, Any], comp_summary: dict[str, Any]) -> str:
    p_str = _fmt_opt_int(prompt_summary["total"])
    c_str = _fmt_opt_int(comp_summary["total"])
    p_cov = _fmt_rate(prompt_summary["coverage"])
    c_cov = _fmt_rate(comp_summary["coverage"])
    return f"{p_str}/{c_str} (cov {p_cov}/{c_cov})"


def render_markdown_report(report: dict[str, Any]) -> str:
    split = report["split"]
    target_freeze = report.get("target_freeze_sha256") or "N/A"
    planned_per_arm = report.get("planned_runs_per_arm", 0)
    excluded = report.get("excluded_runs") or {}
    mismatch_runs = excluded.get("freeze_hash_mismatch") or []
    incomplete_runs = excluded.get("incomplete") or []
    op_fail_runs = report.get("operational_failure_runs") or []

    lines = [
        f"# Swarm Phase 1 Four-Arm Comparison Report (`split={split}`)",
        "",
        f"- Target Freeze Manifest SHA-256: `{target_freeze}`",
        f"- Tasks: {report['task_count']}",
        f"- Planned Runs per Arm: {planned_per_arm}",
        f"- Eligible Completed Runs: {report['run_count']}",
        f"- Excluded Runs: freeze_hash_mismatch={len(mismatch_runs)}, incomplete={len(incomplete_runs)}",
        f"- Operational Failure Runs (separate): {len(op_fail_runs)}",
        "- Note: Pilot Study (Stage A calibration is strictly excluded from Stage B evaluation).",
        "",
        "## Quality & Independently-Evaluated Error Rates",
        "",
        "- **False Acceptance Rate (誤受理率)**: independent FAIL / independently evaluated accepted (`CLAIMED_VERIFIED`); distinct from classical FPR. Unevaluated candidates are excluded from numerator/denominator and shown in Eval Coverage.",
        "- **Excessive Rejection Rate (過剰棄却率)**: independent PASS / independently evaluated eligible rejected candidates; distinct from classical FNR. Unevaluated candidates are excluded from numerator/denominator.",
        "- **Lost-Solution Run Rate (失われた解ラン率, conditional primary metric per SR-23)**: non-operational-failure completed runs with an independent-PASS eligible rejected candidate whose final selected candidate did NOT independently PASS / `lost_solution_run_denominator` (`completed_runs - operational_failure_count`). Operational-failure runs are excluded from both numerator and denominator; denominator 0 is `N/A` (never `0.0`). Do NOT claim arm superiority from this conditional primary metric alone—interpret together with the Auxiliary Metrics section below.",
        "",
        "| Arm | Completed / Planned | Independent Pass Rate (vs Planned) | Weighted Value (scored/denom, missing) | False Acceptance Rate (誤受理率) | Excessive Rejection Rate (過剰棄却率) | Lost-Solution Run Rate (失われた解ラン率) | Eval Coverage (Accepted / Rejected) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm_name, data in report["arms"].items():
        wv_total = _fmt_opt_int(data["weighted_value_total"])
        wv_cell = (
            f"{wv_total} (scored={data['weighted_value_scored_count']}/"
            f"{data['weighted_value_denominator']}, missing={data['weighted_value_missing_count']})"
        )
        far_cell = (
            f"{_fmt_rate(data['false_acceptance_rate'])} "
            f"({data['false_acceptance_count']}/{data['evaluated_accepted_count']})"
        )
        err_cell = (
            f"{_fmt_rate(data['excessive_rejection_rate_candidate'])} "
            f"({data['excessive_rejection_candidate_count']}/{data['evaluated_eligible_rejected_count']})"
        )
        lsr_cell = (
            f"{_fmt_rate(data['lost_solution_run_rate'])} "
            f"({data['lost_solution_run_count']}/{data['lost_solution_run_denominator']})"
        )
        cov_cell = (
            f"{_fmt_rate(data['accepted_evaluation_coverage'])} "
            f"({data['evaluated_accepted_count']}/{data['claimed_verified_count']}) / "
            f"{_fmt_rate(data['rejected_evaluation_coverage'])} "
            f"({data['evaluated_eligible_rejected_count']}/{data['rejected_gate1_passed_candidates']})"
        )
        lines.append(
            f"| `{arm_name}` | {data['completed_runs']}/{data['planned_runs']} | "
            f"{_fmt_rate(data['independent_pass_rate'])} ({data['independent_pass_count']}/{data['planned_runs']}) | "
            f"{wv_cell} | {far_cell} | {err_cell} | {lsr_cell} | {cov_cell} |"
        )

    lines.extend(
        [
            "",
            "## Missing, Excluded & Operational Failure Runs (Separate Accounting)",
            "",
            "- **Operational Failure Accounting (Additive)**: summarizes operational-failure runs (`EXHAUSTED`, `TIMEOUT`, `RESOURCE_ABORTED`, `BLOCKED_EXTERNAL`) and `ABORTED_OPERATIONAL` candidates independently without altering quality FN counts; quality dispositions (`REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`) remain counted in Quality & Error Rates regardless of run verdict, while `ABORTED_OPERATIONAL` is excluded from quality FN (SR-19).",
            "",
            "| Arm | Missing vs Planned | Incomplete (Excluded) | Freeze Hash Mismatch (Excluded) | Operational Failures | Op-Failure Candidates (Aborted / G1-Pass) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for arm_name, data in report["arms"].items():
        lines.append(
            f"| `{arm_name}` | {data['missing_run_count']} | {data['incomplete_run_count']} | "
            f"{data['freeze_hash_mismatch_count']} | {data['operational_failure_count']} | "
            f"{data['operational_failure_aborted_candidate_count']}/{data['operational_failure_candidate_count']} |"
        )

    lines.extend(
        [
            "",
            "## Auxiliary Metrics (Operational & Legacy-Base Sensitivity, SR-23)",
            "",
            "- **Interpretation Note**: `Lost-Solution Run Rate` in the primary table above is a conditional metric excluding operational-failure runs; do NOT claim arm superiority from that conditional primary metric alone. Review operational-failure rates, candidate evaluation counts, and the legacy all-completed sensitivity rate below alongside it.",
            "- **Legacy All-Completed Lost-Solution Rate (`lost_solution_run_rate_all_completed`)**: sensitivity indicator using the pre-SR-23 rule (all completed runs as denominator, including operational-failure runs such as `EXHAUSTED` in numerator and denominator); distinct from the conditional primary metric.",
            "",
            "| Arm | Op-Failure Runs (Rate Planned / Completed) | Op-Failure Breakdown | Gate1-Passed Cands | Eval / Uneval Cands (Known PASS) | Independent Pass Rate (Planned / Completed) | Legacy All-Completed Lost-Solution Rate (Sensitivity) |",
            "| :--- | :---: | :--- | :---: | :---: | :---: | :---: |",
        ]
    )
    for arm_name, data in report["arms"].items():
        aux = data["auxiliary_metrics"]
        breakdown_parts = [
            f"{k}={v}" for k, v in aux["operational_failure_breakdown"].items() if v > 0
        ]
        breakdown_str = ", ".join(breakdown_parts) if breakdown_parts else "none"
        op_rate_cell = (
            f"{aux['operational_failure_run_count']} "
            f"({_fmt_rate(aux['operational_failure_rate_planned'])} / "
            f"{_fmt_rate(aux['operational_failure_rate_completed'])})"
        )
        cand_eval_cell = (
            f"{aux['evaluated_candidate_count']}/{aux['unevaluated_candidate_count']} "
            f"(PASS={aux['known_pass_candidate_count']})"
        )
        pass_rate_cell = (
            f"{_fmt_rate(aux['independent_pass_rate_planned'])} / "
            f"{_fmt_rate(aux['independent_pass_rate_completed'])}"
        )
        legacy_lsr_cell = (
            f"{_fmt_rate(aux['lost_solution_run_rate_all_completed'])} "
            f"({aux['lost_solution_run_count_all_completed']}/{data['completed_runs']})"
        )
        lines.append(
            f"| `{arm_name}` | {op_rate_cell} | {breakdown_str} | "
            f"{aux['gate1_passed_candidate_count']} | {cand_eval_cell} | "
            f"{pass_rate_cell} | {legacy_lsr_cell} |"
        )

    lines.extend(
        [
            "",
            "## Resource & Operational Metrics",
            "",
            "- **Slot-Seconds (スロット秒)** (`gpu_occupancy_sec`): sum of per-slot inference request elapsed times across parallel slots; NOT physical GPU utilization.",
            "- **Tokens**: `NULL` indicates missing measurements (never coerced to `0`); runs in arms that never call a channel are counted as not applicable (N/A) and excluded from coverage; `cov` shows observed measurement coverage.",
            "",
            "| Arm | Wall Time (s) | Slot-Seconds (スロット秒) | Cloud Wait (s) | Local Tokens (P/C) | Cloud Tokens (P/C) | Retries |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for arm_name, data in report["arms"].items():
        r = data["resources"]
        tu = r["token_usage"]
        lines.append(
            f"| `{arm_name}` | {r['wall_time_sec_total']:.2f} | {r['slot_request_sec_total']:.2f} | "
            f"{r['cloud_wait_sec_total']:.2f} | "
            f"{_fmt_token_pair(tu['local_prompt_tokens'], tu['local_completion_tokens'])} | "
            f"{_fmt_token_pair(tu['cloud_prompt_tokens'], tu['cloud_completion_tokens'])} | "
            f"{r['retry_count_total']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Phase 1 4-arm comparison report.")
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--split", choices=["calibration", "evaluation"], default="evaluation")
    parser.add_argument("--freeze-sha256", default=None, help="Target experiment freeze manifest SHA-256")
    parser.add_argument(
        "--planned-runs-per-arm",
        type=int,
        default=None,
        help="Planned run count per arm (defaults to 6 for evaluation, 2 for calibration)",
    )
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    args = parser.parse_args(argv)

    db = SwarmDB(args.db_path)
    try:
        report = compute_split_report(
            db,
            args.split,
            freeze_sha256=args.freeze_sha256,
            planned_runs_per_arm=args.planned_runs_per_arm,
        )
    finally:
        db.close()

    md = render_markdown_report(report)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_md:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md, encoding="utf-8")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
