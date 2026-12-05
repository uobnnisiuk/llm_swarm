#!/usr/bin/env python3
"""Hidden Test Pre-flight Validator (AT-05 / EXPERIMENT_PROTOCOL.md Section 3).

Verifies for every calibration/evaluation task BEFORE experiments start:
1. Unpatched base snapshot + Hidden Test -> MUST FAIL (exit_code != 0)
2. Base snapshot + Known fix patch + Hidden Test -> MUST PASS (exit_code == 0)
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from orchestrator.evaluator import (
    EvaluationFailureCategory,
    apply_hidden_assets,
    apply_patch_file,
    classify_command_failure,
    detect_zero_tests_discovered,
)
from orchestrator.execution_backend import CommandResult, ExecutionBackend, LocalSubprocessBackend
from scripts.snapshot_builder import materialize_isolated_workspace

_BUILD_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\berror\s+CS\d{4}\b", re.IGNORECASE),
    re.compile(r"\berror\s+MSB\d{4}\b", re.IGNORECASE),
    re.compile(r"\bBuild FAILED\b", re.IGNORECASE),
    re.compile(r"\bCompilation failed\b", re.IGNORECASE),
    re.compile(r"\bbuild error\b", re.IGNORECASE),
    re.compile(r"\bSyntaxError:", re.IGNORECASE),
    re.compile(r"\bIndentationError:", re.IGNORECASE),
    re.compile(r"\bImportError:", re.IGNORECASE),
    re.compile(r"\bModuleNotFoundError:", re.IGNORECASE),
    re.compile(r"\berror\s+TS\d{4}\b", re.IGNORECASE),
    re.compile(r"\bERROR collecting\b", re.IGNORECASE),
    re.compile(r"\bFailed to restore\b", re.IGNORECASE),
)

_EVAL_ERROR_CLASSIFICATIONS = frozenset(
    {
        "BUILD_ERROR",
        "ENVIRONMENT_ERROR",
        "NO_TESTS_DISCOVERED",
        "HIDDEN_APPLY_ERROR",
    }
)


def classify_preflight_unpatched_result(res: CommandResult) -> tuple[str, str]:
    """Classify unpatched preflight execution so only genuine test failures count as refutations."""
    zero_reason = detect_zero_tests_discovered(res)
    if zero_reason is not None:
        return "NO_TESTS_DISCOVERED", zero_reason
    if res.exit_code == 0:
        return "UNEXPECTED_PASS", "exit_code=0"

    cat, reason = classify_command_failure(res)
    if cat == EvaluationFailureCategory.ENVIRONMENT_FAILURE:
        return "ENVIRONMENT_ERROR", reason

    combined = f"{res.stdout}\n{res.stderr}"
    for pat in _BUILD_ERROR_PATTERNS:
        m = pat.search(combined)
        if m:
            return "BUILD_ERROR", f"build/compile error ({m.group(0)})"

    return "TEST_FAILURE", f"test failed with exit_code={res.exit_code}"


@dataclass
class PreflightResult:
    task_id: str
    passed: bool
    unpatched_failed_as_expected: bool
    unpatched_exit_code: int
    patched_passed_as_expected: bool
    patched_exit_code: int
    detail: str
    unpatched_classification: str = "UNKNOWN"
    evaluation_error: bool = False


def run_hidden_preflight(
    *,
    task_id: str,
    snapshot_tar: Path,
    hidden_eval_dir: Path,
    known_fix_patch: Path,
    test_command: str,
    backend: ExecutionBackend | None = None,
    nuget_cache_dir: Path | None = None,
) -> PreflightResult:
    exec_backend = backend or LocalSubprocessBackend()

    # Check 1: Unpatched snapshot + Hidden Test MUST FAIL with a genuine test failure
    tmp_unpatched = Path(tempfile.mkdtemp(prefix=f"preflight_unpatched_{task_id}_"))
    try:
        ws1 = tmp_unpatched / "ws"
        materialize_isolated_workspace(snapshot_tar, ws1)
        ok_h1, msg_h1 = apply_hidden_assets(ws1, hidden_eval_dir)
        if not ok_h1:
            return PreflightResult(
                task_id=task_id,
                passed=False,
                unpatched_failed_as_expected=False,
                unpatched_exit_code=-1,
                patched_passed_as_expected=False,
                patched_exit_code=-1,
                detail=f"PREFLIGHT EVALUATION ERROR (HIDDEN_APPLY_ERROR): Failed applying hidden assets to unpatched base: {msg_h1}",
                unpatched_classification="HIDDEN_APPLY_ERROR",
                evaluation_error=True,
            )
        res_unpatched = exec_backend.run_command(
            workdir=ws1,
            command=test_command,
            network="none",
            nuget_cache_dir=nuget_cache_dir,
        )
    finally:
        shutil.rmtree(tmp_unpatched, ignore_errors=False)

    unpatched_cls, unpatched_reason = classify_preflight_unpatched_result(res_unpatched)
    if unpatched_cls in _EVAL_ERROR_CLASSIFICATIONS:
        return PreflightResult(
            task_id=task_id,
            passed=False,
            unpatched_failed_as_expected=False,
            unpatched_exit_code=res_unpatched.exit_code,
            patched_passed_as_expected=False,
            patched_exit_code=-1,
            detail=(
                f"PREFLIGHT EVALUATION ERROR ({unpatched_cls}): unpatched run failed due to "
                f"{unpatched_reason}, not a valid test refutation (exit={res_unpatched.exit_code})."
            ),
            unpatched_classification=unpatched_cls,
            evaluation_error=True,
        )

    unpatched_ok = unpatched_cls == "TEST_FAILURE"

    # Check 2: Base snapshot + Known fix patch + Hidden Test MUST PASS
    tmp_patched = Path(tempfile.mkdtemp(prefix=f"preflight_patched_{task_id}_"))
    try:
        ws2 = tmp_patched / "ws"
        materialize_isolated_workspace(snapshot_tar, ws2)
        ok_fix, msg_fix = apply_patch_file(ws2, known_fix_patch)
        if not ok_fix:
            return PreflightResult(
                task_id=task_id,
                passed=False,
                unpatched_failed_as_expected=unpatched_ok,
                unpatched_exit_code=res_unpatched.exit_code,
                patched_passed_as_expected=False,
                patched_exit_code=-1,
                detail=f"PREFLIGHT EVALUATION ERROR: Failed applying known fix patch: {msg_fix}",
                unpatched_classification=unpatched_cls,
                evaluation_error=True,
            )
        ok_h2, msg_h2 = apply_hidden_assets(ws2, hidden_eval_dir)
        if not ok_h2:
            return PreflightResult(
                task_id=task_id,
                passed=False,
                unpatched_failed_as_expected=unpatched_ok,
                unpatched_exit_code=res_unpatched.exit_code,
                patched_passed_as_expected=False,
                patched_exit_code=-1,
                detail=f"PREFLIGHT EVALUATION ERROR (HIDDEN_APPLY_ERROR): Failed applying hidden assets to patched base: {msg_h2}",
                unpatched_classification=unpatched_cls,
                evaluation_error=True,
            )
        res_patched = exec_backend.run_command(
            workdir=ws2,
            command=test_command,
            network="none",
            nuget_cache_dir=nuget_cache_dir,
        )
    finally:
        shutil.rmtree(tmp_patched, ignore_errors=False)

    patched_zero = detect_zero_tests_discovered(res_patched)
    eval_error = False
    if patched_zero is not None:
        patched_ok = False
        eval_error = True
        detail = (
            f"PREFLIGHT EVALUATION ERROR (NO_TESTS_DISCOVERED): known-fix run discovered 0 tests "
            f"({patched_zero})."
        )
    elif res_patched.exit_code != 0:
        patched_ok = False
        p_cls, p_reason = classify_preflight_unpatched_result(res_patched)
        if p_cls in _EVAL_ERROR_CLASSIFICATIONS:
            eval_error = True
            detail = (
                f"PREFLIGHT EVALUATION ERROR ({p_cls}): known-fix run hit {p_reason} "
                f"(exit={res_patched.exit_code})."
            )
        else:
            detail = f"PREFLIGHT FAIL: known-fix FAILED hidden test (exit={res_patched.exit_code})."
    else:
        patched_ok = True
        if unpatched_ok:
            detail = "PREFLIGHT PASS: unpatched failed with test failure and known-fix passed."
        else:
            detail = "PREFLIGHT FAIL: unpatched base unexpectedly PASSED hidden test (vacuous test)."

    overall = unpatched_ok and patched_ok and not eval_error

    return PreflightResult(
        task_id=task_id,
        passed=overall,
        unpatched_failed_as_expected=unpatched_ok,
        unpatched_exit_code=res_unpatched.exit_code,
        patched_passed_as_expected=patched_ok,
        patched_exit_code=res_patched.exit_code,
        detail=detail,
        unpatched_classification=unpatched_cls,
        evaluation_error=eval_error,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate Hidden Test pre-flight invariants.")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--snapshot-tar", required=True, type=Path)
    parser.add_argument("--hidden-eval-dir", required=True, type=Path)
    parser.add_argument("--known-fix-patch", required=True, type=Path)
    parser.add_argument("--test-command", required=True)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args(argv)

    result = run_hidden_preflight(
        task_id=args.task_id,
        snapshot_tar=args.snapshot_tar,
        hidden_eval_dir=args.hidden_eval_dir,
        known_fix_patch=args.known_fix_patch,
        test_command=args.test_command,
    )
    rendered = json.dumps(asdict(result), indent=2, ensure_ascii=False)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
