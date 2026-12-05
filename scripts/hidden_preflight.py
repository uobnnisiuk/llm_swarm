#!/usr/bin/env python3
"""Hidden Test Pre-flight Validator (AT-05 / EXPERIMENT_PROTOCOL.md Section 3).

Verifies for every calibration/evaluation task BEFORE experiments start:
1. Unpatched base snapshot + Hidden Test -> MUST FAIL (exit_code != 0)
2. Base snapshot + Known fix patch + Hidden Test -> MUST PASS (exit_code == 0)
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from orchestrator.evaluator import apply_hidden_assets, apply_patch_file
from orchestrator.execution_backend import ExecutionBackend, LocalSubprocessBackend
from scripts.snapshot_builder import materialize_isolated_workspace


@dataclass
class PreflightResult:
    task_id: str
    passed: bool
    unpatched_failed_as_expected: bool
    unpatched_exit_code: int
    patched_passed_as_expected: bool
    patched_exit_code: int
    detail: str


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

    # Check 1: Unpatched snapshot + Hidden Test MUST FAIL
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
                detail=f"Failed applying hidden assets to unpatched base: {msg_h1}",
            )
        res_unpatched = exec_backend.run_command(
            workdir=ws1,
            command=test_command,
            network="none",
            nuget_cache_dir=nuget_cache_dir,
        )
    finally:
        shutil.rmtree(tmp_unpatched, ignore_errors=False)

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
                unpatched_failed_as_expected=(res_unpatched.exit_code != 0),
                unpatched_exit_code=res_unpatched.exit_code,
                patched_passed_as_expected=False,
                patched_exit_code=-1,
                detail=f"Failed applying known fix patch: {msg_fix}",
            )
        ok_h2, msg_h2 = apply_hidden_assets(ws2, hidden_eval_dir)
        if not ok_h2:
            return PreflightResult(
                task_id=task_id,
                passed=False,
                unpatched_failed_as_expected=(res_unpatched.exit_code != 0),
                unpatched_exit_code=res_unpatched.exit_code,
                patched_passed_as_expected=False,
                patched_exit_code=-1,
                detail=f"Failed applying hidden assets to patched base: {msg_h2}",
            )
        res_patched = exec_backend.run_command(
            workdir=ws2,
            command=test_command,
            network="none",
            nuget_cache_dir=nuget_cache_dir,
        )
    finally:
        shutil.rmtree(tmp_patched, ignore_errors=False)

    unpatched_ok = res_unpatched.exit_code != 0
    patched_ok = res_patched.exit_code == 0
    overall = unpatched_ok and patched_ok

    if overall:
        detail = "PREFLIGHT PASS: unpatched failed and known-fix passed."
    elif not unpatched_ok:
        detail = "PREFLIGHT FAIL: unpatched base unexpectedly PASSED hidden test (vacuous test)."
    else:
        detail = f"PREFLIGHT FAIL: known-fix FAILED hidden test (exit={res_patched.exit_code})."

    return PreflightResult(
        task_id=task_id,
        passed=overall,
        unpatched_failed_as_expected=unpatched_ok,
        unpatched_exit_code=res_unpatched.exit_code,
        patched_passed_as_expected=patched_ok,
        patched_exit_code=res_patched.exit_code,
        detail=detail,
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
