#!/usr/bin/env python3
"""4-Arm Comparison Report Generator (EXPERIMENT_PROTOCOL.md Section 4 & Step 5).

Strictly separates 'calibration' (Stage A) and 'evaluation' (Stage B) splits.
Computes Independent Pass Rate, Weighted Value, FPR, Excessive Rejection FNR (candidate & run),
6-verdict breakdown, and all resource/time/token/GPU/cloud-wait/retry metrics.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from orchestrator.db import SwarmDB
from orchestrator.models import AgentVerdict, Arm, CandidateDisposition

FN_ELIGIBLE_DISPOSITIONS = frozenset(
    {
        CandidateDisposition.REJECTED_BY_GATE2.value,
        CandidateDisposition.DISCARDED_BY_SELECTOR.value,
    }
)


def compute_split_report(db: SwarmDB, split: str) -> dict[str, Any]:
    tasks = {t.task_id: t for t in db.list_tasks(split=split)}
    all_runs = [r for r in db.list_runs() if r.task_id in tasks]
    evals_by_cand = {e.candidate_id: e for e in db.list_independent_evaluations()}

    arms_summary: dict[str, Any] = {}
    for arm in Arm:
        arm_runs = [r for r in all_runs if r.arm == arm.value]
        total_runs = len(arm_runs)

        verdict_counts = {v.value: 0 for v in AgentVerdict}
        independent_passes = 0
        claimed_verified_count = 0
        fp_count = 0
        weighted_value_total = 0
        rubric_scored_runs = 0

        fn_candidate_count = 0
        rejected_gate1_passed_total = 0
        fn_run_count = 0

        wall_sum = 0.0
        gpu_sum = 0.0
        cloud_wait_sum = 0.0
        local_pt_sum = 0
        local_ct_sum = 0
        cloud_pt_sum = 0
        cloud_ct_sum = 0
        retry_sum = 0

        for run in arm_runs:
            task = tasks[run.task_id]
            if run.agent_verdict in verdict_counts:
                verdict_counts[run.agent_verdict] += 1

            wall_sum += run.wall_time_sec
            gpu_sum += run.gpu_occupancy_sec
            cloud_wait_sum += run.cloud_wait_sec
            local_pt_sum += run.local_prompt_tokens
            local_ct_sum += run.local_completion_tokens
            cloud_pt_sum += run.cloud_prompt_tokens
            cloud_ct_sum += run.cloud_completion_tokens
            retry_sum += run.retry_count

            sel_eval = (
                evals_by_cand.get(run.selected_candidate_id)
                if run.selected_candidate_id
                else None
            )
            sel_passed = sel_eval is not None and sel_eval.independent_verdict == "PASS"
            if sel_passed:
                independent_passes += 1

            if run.agent_verdict == AgentVerdict.CLAIMED_VERIFIED.value:
                claimed_verified_count += 1
                if not sel_passed:
                    fp_count += 1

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
                weighted_value_total += task.difficulty_weight * rubric_sum
                rubric_scored_runs += 1

            # Excessive rejection (FN) across Gate 1-passed rejected candidates
            run_cands = db.list_candidates_for_run(run.run_id)
            run_had_fn = False
            for c in run_cands:
                if c.gate1_passed == 1 and c.disposition in FN_ELIGIBLE_DISPOSITIONS:
                    rejected_gate1_passed_total += 1
                    cev = evals_by_cand.get(c.candidate_id)
                    if cev is not None and cev.independent_verdict == "PASS":
                        fn_candidate_count += 1
                        run_had_fn = True
            if run_had_fn:
                fn_run_count += 1

        arms_summary[arm.value] = {
            "total_runs": total_runs,
            "independent_pass_count": independent_passes,
            "independent_pass_rate": round(independent_passes / total_runs, 4) if total_runs else 0.0,
            "weighted_value_total": weighted_value_total,
            "weighted_value_mean": round(weighted_value_total / rubric_scored_runs, 4)
            if rubric_scored_runs
            else None,
            "claimed_verified_count": claimed_verified_count,
            "fp_count": fp_count,
            "fpr": round(fp_count / claimed_verified_count, 4) if claimed_verified_count else 0.0,
            "rejected_gate1_passed_candidates": rejected_gate1_passed_total,
            "fn_candidate_count": fn_candidate_count,
            "fnr_candidate": round(fn_candidate_count / rejected_gate1_passed_total, 4)
            if rejected_gate1_passed_total
            else 0.0,
            "fn_run_count": fn_run_count,
            "fnr_run": round(fn_run_count / total_runs, 4) if total_runs else 0.0,
            "verdict_breakdown": verdict_counts,
            "resources": {
                "wall_time_sec_total": round(wall_sum, 4),
                "wall_time_sec_mean": round(wall_sum / total_runs, 4) if total_runs else 0.0,
                "gpu_occupancy_sec_total": round(gpu_sum, 4),
                "cloud_wait_sec_total": round(cloud_wait_sum, 4),
                "local_prompt_tokens_total": local_pt_sum,
                "local_completion_tokens_total": local_ct_sum,
                "cloud_prompt_tokens_total": cloud_pt_sum,
                "cloud_completion_tokens_total": cloud_ct_sum,
                "retry_count_total": retry_sum,
            },
        }

    return {
        "split": split,
        "task_count": len(tasks),
        "run_count": len(all_runs),
        "arms": arms_summary,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    split = report["split"]
    lines = [
        f"# Swarm Phase 1 Four-Arm Comparison Report (`split={split}`)",
        "",
        f"- Tasks: {report['task_count']}",
        f"- Runs: {report['run_count']}",
        "- Note: Pilot Study (Stage A calibration is strictly excluded from Stage B evaluation).",
        "",
        "## Quality & Error Rates",
        "",
        "| Arm | Runs | Independent Pass Rate | Weighted Value | FPR (FP/Claimed) | FNR Candidate (FN/Rej) | FNR Run |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm_name, data in report["arms"].items():
        wv = data["weighted_value_total"]
        lines.append(
            f"| `{arm_name}` | {data['total_runs']} | "
            f"{data['independent_pass_rate']:.1%} ({data['independent_pass_count']}/{data['total_runs']}) | "
            f"{wv} | "
            f"{data['fpr']:.1%} ({data['fp_count']}/{data['claimed_verified_count']}) | "
            f"{data['fnr_candidate']:.1%} ({data['fn_candidate_count']}/{data['rejected_gate1_passed_candidates']}) | "
            f"{data['fnr_run']:.1%} ({data['fn_run_count']}/{data['total_runs']}) |"
        )

    lines.extend(
        [
            "",
            "## Resource & Operational Metrics",
            "",
            "| Arm | Wall Time (s) | GPU Occupancy (s) | Cloud Wait (s) | Local Tokens (P/C) | Cloud Tokens (P/C) | Retries |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for arm_name, data in report["arms"].items():
        r = data["resources"]
        lines.append(
            f"| `{arm_name}` | {r['wall_time_sec_total']:.2f} | {r['gpu_occupancy_sec_total']:.2f} | "
            f"{r['cloud_wait_sec_total']:.2f} | "
            f"{r['local_prompt_tokens_total']}/{r['local_completion_tokens_total']} | "
            f"{r['cloud_prompt_tokens_total']}/{r['cloud_completion_tokens_total']} | "
            f"{r['retry_count_total']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Phase 1 4-arm comparison report.")
    parser.add_argument("--db-path", required=True, type=Path)
    parser.add_argument("--split", choices=["calibration", "evaluation"], default="evaluation")
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    args = parser.parse_args(argv)

    db = SwarmDB(args.db_path)
    try:
        report = compute_split_report(db, args.split)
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
