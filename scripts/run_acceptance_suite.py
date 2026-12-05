#!/usr/bin/env python3
"""Run all Agy-executable acceptance tests and archive timestamped evidence logs.

Saves logs to ledger_repo/audit/acceptance/<AT-ID>_<YYYYMMDD>.log per ACCEPTANCE_TESTS.md.
未実行を含む場合は受入完了とみなさない。スモーク確認は unittest を直接実行すること。
"""

from __future__ import annotations

import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ACCEPTANCE_DIR = REPO_ROOT / "ledger_repo" / "audit" / "acceptance"

# Mapping of Acceptance Test ID -> unittest target(s) runnable on Agy
AGY_ACCEPTANCE_MATRIX: list[tuple[str, str, list[str]]] = [
    (
        "AT-01",
        "Production non-interference & static safety audit (Agy portion)",
        [
            "tests.test_step6_syntax_and_at01_audit.TestStep6SyntaxAndAT01Audit.test_at01_no_production_write_target_or_paid_api_key_assumption",
            "tests.test_step6_syntax_and_at01_audit.TestStep6SyntaxAndAT01Audit.test_at01_no_forbidden_leak_tokens",
            "tests.test_step6_syntax_and_at01_audit.TestStep6SyntaxAndAT01Audit.test_mechanical_syntax_validation_sql_yaml_json_shell_python",
        ],
    ),
    (
        "AT-02",
        "Git history stripping & leakage prevention (Agy portion + read-only CAL-01/CAL-02 strip verify)",
        [
            "tests.test_step2_snapshot_gate1_backend.TestStep2SnapshotGate1Backend.test_at02_snapshot_stripping_and_leakage_scan",
            "tests.test_step6_syntax_and_at01_audit.TestStep6SyntaxAndAT01Audit.test_at02_real_readonly_cal_commits_strip_history_cleanly",
        ],
    ),
    (
        "AT-03",
        "Hidden Test physical isolation & immediate temp cleanup (Agy portion)",
        [
            "tests.test_step5_evaluator_preflight_report.TestStep5EvaluatorPreflightReport.test_at03_and_at09_isolation_separation_fp_and_fn_reporting",
        ],
    ),
    (
        "AT-04",
        "Protected path rejection incl. untracked additions - exit code 10 (Agy complete)",
        [
            "tests.test_step2_snapshot_gate1_backend.TestStep2SnapshotGate1Backend.test_at04_protected_paths_all_four_patterns_and_shell_script",
        ],
    ),
    (
        "AT-05-MOCK",
        "Hidden Test pre-flight logic verification on mock fixture (real CAL/EVAL tasks delegated to Muse)",
        [
            "tests.test_step5_evaluator_preflight_report.TestStep5EvaluatorPreflightReport.test_at05_hidden_preflight_valid_and_invalid_cases",
        ],
    ),
    (
        "AT-07-MOCK",
        "OOMKill exit-137 detection -> RESOURCE_ABORTED mock verification (real K8/EVO cgroup OOM delegated to Muse)",
        [
            "tests.test_step2_snapshot_gate1_backend.TestStep2SnapshotGate1Backend.test_gate1_detects_oom_kill_exit_137",
            "tests.test_step4_state_machine_scheduler_reconcile.TestStep4StateMachineSchedulerReconcile.test_consecutive_identical_error_early_stop_and_oom_resource_aborted",
        ],
    ),
    (
        "AT-08",
        "Mode A / Mode B config-only execution backend switch (Agy portion)",
        [
            "tests.test_step2_snapshot_gate1_backend.TestStep2SnapshotGate1Backend.test_at08_mode_a_and_mode_b_switch_via_config_only",
        ],
    ),
    (
        "AT-09",
        "Verdict separation & rejected candidate evaluation FP/FN (Agy complete)",
        [
            "tests.test_step5_evaluator_preflight_report.TestStep5EvaluatorPreflightReport.test_at03_and_at09_isolation_separation_fp_and_fn_reporting",
        ],
    ),
    (
        "AT-10",
        "Refutation evidence DB constraint & all metrics recording across 4 arms (Agy complete)",
        [
            "tests.test_step1_persistence_and_backup.TestStep1PersistenceAndBackup.test_claimed_refuted_requires_non_empty_evidence_ref",
            "tests.test_step4_state_machine_scheduler_reconcile.TestStep4StateMachineSchedulerReconcile.test_four_arms_e2e_and_at10_all_metrics_recorded",
        ],
    ),
    (
        "AT-11",
        "Patch SHA-256 binding & stale approval invalidation STALE_HASH (Agy complete)",
        [
            "tests.test_step3_idempotency_and_cloud_review.TestStep3IdempotencyAndCloudReview.test_at11_stale_patch_hash_approval_is_invalidated",
        ],
    ),
    (
        "AT-12",
        "Cloud review YAML parse & crash-after-send external op idempotency (Agy mock complete; real GitHub PR delegated to Muse)",
        [
            "tests.test_step3_idempotency_and_cloud_review.TestStep3IdempotencyAndCloudReview.test_at12_crash_after_remote_post_idempotency_no_duplicate",
            "tests.test_step3_idempotency_and_cloud_review.TestStep3IdempotencyAndCloudReview.test_malformed_yaml_and_production_repo_guard",
        ],
    ),
    (
        "AT-13",
        "Real SIGKILL (kill -9) during GATE1_VERIFYING & startup Reconcile recovery (Agy complete)",
        [
            "tests.test_step4_state_machine_scheduler_reconcile.TestStep4StateMachineSchedulerReconcile.test_at13_real_sigkill_during_gate1_verifying_and_reconcile_resume",
        ],
    ),
    (
        "AT-14",
        "Backup restore & tampered ledger_git_sha Fail-Closed halt (Agy complete)",
        [
            "tests.test_step1_persistence_and_backup.TestStep1PersistenceAndBackup.test_two_phase_sync_backup_restore_and_fail_closed",
        ],
    ),
]


_SKIPPED_SUMMARY_RE = re.compile(
    r"^(?:OK|FAILED)\s*\(.*?\bskipped=(\d+)\b.*?\)\s*$",
    re.MULTILINE,
)


def _count_skipped(stderr: str) -> int:
    """Count skipped tests from unittest summary lines in stderr."""
    matches = _SKIPPED_SUMMARY_RE.findall(stderr)
    return int(matches[-1]) if matches else 0


def main() -> int:
    ACCEPTANCE_DIR.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    all_passed = True

    for at_id, description, targets in AGY_ACCEPTANCE_MATRIX:
        cmd = [sys.executable, "-m", "unittest", "-v", *targets]
        ts_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        res = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        ts_end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        skipped = _count_skipped(res.stderr)
        if res.returncode != 0:
            status = "FAIL"
            all_passed = False
        elif skipped > 0:
            status = "NOT_RUN"
            all_passed = False
        else:
            status = "PASS"

        log_path = ACCEPTANCE_DIR / f"{at_id}_{date_tag}.log"
        log_content = (
            f"AT-ID: {at_id}\n"
            f"Description: {description}\n"
            f"Started-UTC: {ts_start}\n"
            f"Finished-UTC: {ts_end}\n"
            f"Command: {' '.join(cmd)}\n"
            f"Exit-Code: {res.returncode}\n"
            f"Skipped: {skipped}\n"
            f"Result: {status}\n"
            f"--- STDOUT ---\n{res.stdout}\n"
            f"--- STDERR ---\n{res.stderr}\n"
        )
        log_path.write_text(log_content, encoding="utf-8")
        print(
            f"[{status}] {at_id}: {log_path.relative_to(REPO_ROOT)} "
            f"(exit={res.returncode}, skipped={skipped})"
        )

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
