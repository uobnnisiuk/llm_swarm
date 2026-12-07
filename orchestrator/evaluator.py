"""Independent Evaluator: physically isolated Hidden Test execution for selected and rejected candidates.

Reference: DESIGN.md Section 7, EXPERIMENT_PROTOCOL.md Section 4, ACCEPTANCE_TESTS.md AT-03, AT-09.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import tempfile
from enum import Enum
from pathlib import Path
from typing import Any

from orchestrator.config import load_yaml_file
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import CommandResult, ExecutionBackend
from orchestrator.models import (
    CandidateDisposition,
    CandidateRecord,
    IndependentEvaluationRecord,
    RunState,
)
from orchestrator.sync_backup import LedgerIntegrityError, LedgerSyncBackup
from scripts.snapshot_builder import materialize_isolated_workspace

EVALUABLE_DISPOSITIONS = frozenset(
    {
        CandidateDisposition.SELECTED_FINAL.value,
        CandidateDisposition.REJECTED_BY_GATE2.value,
        CandidateDisposition.DISCARDED_BY_SELECTOR.value,
    }
)

EVAL_TEMP_PREFIX = "swarm_eval_"


class EvaluationFailureCategory(str, Enum):
    """Distinct failure causes so infra/apply/config errors never mix into candidate quality FAIL."""

    HIDDEN_APPLY_FAILURE = "HIDDEN_APPLY_FAILURE"
    ENVIRONMENT_FAILURE = "ENVIRONMENT_FAILURE"
    CONFIG_ERROR = "CONFIG_ERROR"
    NOT_RUN = "NOT_RUN"
    CANDIDATE_QUALITY_FAIL = "CANDIDATE_QUALITY_FAIL"


class EvaluationError(RuntimeError):
    """Raised when independent evaluation cannot produce a valid PASS/FAIL verdict (NOT_RUN)."""

    def __init__(
        self,
        message: str,
        *,
        failure_category: EvaluationFailureCategory,
        status: str = "NOT_RUN",
        candidate_id: str | None = None,
        log_path: Path | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_category = failure_category
        self.status = status
        self.candidate_id = candidate_id
        self.log_path = log_path


class EvaluationConfigError(EvaluationError):
    """Raised when evaluator configuration (hidden_test_command or CI steps) is missing/invalid."""

    def __init__(
        self,
        message: str,
        *,
        candidate_id: str | None = None,
        log_path: Path | None = None,
    ) -> None:
        super().__init__(
            message,
            failure_category=EvaluationFailureCategory.CONFIG_ERROR,
            status="NOT_RUN",
            candidate_id=candidate_id,
            log_path=log_path,
        )


_ZERO_TESTS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bno test is available\b", re.IGNORECASE),
    re.compile(r"\btotal tests:\s*0\b", re.IGNORECASE),
    re.compile(r"\bcollected 0 items\b", re.IGNORECASE),
    re.compile(r"\bno tests ran\b", re.IGNORECASE),
    re.compile(r"\bran 0 tests\b", re.IGNORECASE),
    re.compile(r"\b0 tests run\b", re.IGNORECASE),
)

_ENV_FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"cannot connect to the docker daemon", re.IGNORECASE),
    re.compile(r"docker:\s*error response from daemon", re.IGNORECASE),
    re.compile(r"no space left on device", re.IGNORECASE),
    re.compile(r"command not found", re.IGNORECASE),
    re.compile(r"no such file or directory", re.IGNORECASE),
    re.compile(r"permission denied", re.IGNORECASE),
    re.compile(r"out of memory|oom-kill", re.IGNORECASE),
    re.compile(r"timed out", re.IGNORECASE),
    re.compile(r"\bNU1301\b|unable to load the service index", re.IGNORECASE),
    re.compile(r"ssh:\s*connect to host", re.IGNORECASE),
)


def detect_zero_tests_discovered(res: CommandResult) -> str | None:
    """Return a reason string if the test runner discovered 0 tests, else None."""
    if res.exit_code == 5:
        return "test runner exited with code 5 (no tests collected)"
    combined = f"{res.stdout}\n{res.stderr}"
    for pat in _ZERO_TESTS_PATTERNS:
        m = pat.search(combined)
        if m:
            return f"zero tests discovered ({m.group(0)})"
    return None


def classify_command_failure(res: CommandResult) -> tuple[EvaluationFailureCategory, str]:
    """Classify a non-zero CommandResult into ENVIRONMENT_FAILURE or CANDIDATE_QUALITY_FAIL."""
    if res.oom_killed or res.exit_code == 137:
        return EvaluationFailureCategory.ENVIRONMENT_FAILURE, "OOMKill (exit 137)"
    if res.exit_code == 124:
        return EvaluationFailureCategory.ENVIRONMENT_FAILURE, "command timed out (exit 124)"
    if res.exit_code == 125:
        return EvaluationFailureCategory.ENVIRONMENT_FAILURE, "container runtime error (exit 125)"
    if res.exit_code == 126:
        return EvaluationFailureCategory.ENVIRONMENT_FAILURE, "command cannot execute (exit 126)"
    if res.exit_code == 127:
        return EvaluationFailureCategory.ENVIRONMENT_FAILURE, "command not found (exit 127)"
    if res.exit_code < 0 or res.exit_code in (134, 139, 143):
        return (
            EvaluationFailureCategory.ENVIRONMENT_FAILURE,
            f"process terminated by signal (exit {res.exit_code})",
        )
    combined = f"{res.stdout}\n{res.stderr}"
    for pat in _ENV_FAILURE_PATTERNS:
        m = pat.search(combined)
        if m:
            return (
                EvaluationFailureCategory.ENVIRONMENT_FAILURE,
                f"environment error ({m.group(0)})",
            )
    return (
        EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL,
        f"command failed with exit_code={res.exit_code}",
    )


def sweep_stale_eval_temp_dirs(temp_root: Path | None = None) -> list[Path]:
    """Sweep leftover ephemeral evaluation workspaces (recovery path independent of finally)."""
    base = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    removed: list[Path] = []
    if not base.is_dir():
        return removed
    for entry in sorted(base.iterdir()):
        if entry.is_dir() and entry.name.startswith(EVAL_TEMP_PREFIX):
            shutil.rmtree(entry, ignore_errors=False)
            removed.append(entry)
    return removed


def apply_patch_file(workdir: Path, patch_path: Path) -> tuple[bool, str]:
    patch_text = patch_path.read_text(encoding="utf-8")
    if not patch_text.strip():
        return True, "empty patch"
    res = subprocess.run(
        ["git", "-C", str(workdir), "apply", "--whitespace=nowarn", str(patch_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return False, res.stderr.strip() or res.stdout.strip()
    return True, "applied"


def has_hidden_assets(hidden_eval_dir: Path) -> tuple[bool, str]:
    """Check whether hidden_eval_dir exists and contains at least one non-empty hidden asset."""
    if not hidden_eval_dir.is_dir():
        return False, f"Hidden eval dir missing: {hidden_eval_dir}"

    asset_count = 0
    for p in sorted(hidden_eval_dir.glob("*.patch")):
        if p.is_file() and p.read_text(encoding="utf-8").strip():
            asset_count += 1

    overlay_dir = hidden_eval_dir / "overlay"
    if overlay_dir.is_dir():
        for src_file in sorted(overlay_dir.rglob("*")):
            if src_file.is_file():
                asset_count += 1

    if asset_count == 0:
        return False, f"NOT_RUN: no hidden test assets found in {hidden_eval_dir}"
    return True, f"found {asset_count} hidden asset(s)"


def apply_hidden_assets(workdir: Path, hidden_eval_dir: Path) -> tuple[bool, str]:
    """Apply Hidden Test assets from a 0700 admin-only directory into an ephemeral eval workdir.

    Supports both:
    - unified diff files (*.patch) applied via `git apply`
    - overlay files under `overlay/` copied relative to workdir root

    Returns (False, "NOT_RUN: ...") if the directory is missing or contains zero hidden assets.
    """
    if not hidden_eval_dir.is_dir():
        return False, f"Hidden eval dir missing: {hidden_eval_dir}"

    applied_count = 0
    patches = sorted(hidden_eval_dir.glob("*.patch"))
    for p in patches:
        if not p.is_file():
            continue
        if not p.read_text(encoding="utf-8").strip():
            continue
        ok, msg = apply_patch_file(workdir, p)
        if not ok:
            return False, f"Failed applying hidden patch {p.name}: {msg}"
        applied_count += 1

    overlay_dir = hidden_eval_dir / "overlay"
    if overlay_dir.is_dir():
        for src_file in sorted(overlay_dir.rglob("*")):
            if src_file.is_dir():
                continue
            rel = src_file.relative_to(overlay_dir)
            dest = workdir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest)
            applied_count += 1

    if applied_count == 0:
        return False, f"NOT_RUN: no hidden test assets found in {hidden_eval_dir}"

    return True, f"hidden assets applied ({applied_count} item(s))"


def load_hidden_test_command(hidden_eval_dir: Path) -> str | None:
    """Load required hidden test command from hidden_eval_dir/eval_config.yaml."""
    cfg_path = hidden_eval_dir / "eval_config.yaml"
    if cfg_path.exists():
        data = load_yaml_file(cfg_path)
        cmd = data.get("hidden_test_command")
        if cmd is not None and str(cmd).strip():
            return str(cmd).strip()
    return None


class IndependentEvaluator:
    """Evaluates COMPLETED_AGENT_PHASE runs against isolated Hidden Tests + full CI harness."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        sync_backup: LedgerSyncBackup,
        backend: ExecutionBackend,
        snapshots_dir: Path,
        nuget_cache_dir: Path | None = None,
        eval_temp_root: Path | None = None,
    ) -> None:
        self.db = db
        self.sync = sync_backup
        self.backend = backend
        self.snapshots_dir = Path(snapshots_dir)
        self.nuget_cache_dir = nuget_cache_dir
        self.eval_temp_root = (
            Path(eval_temp_root) if eval_temp_root is not None else Path(tempfile.gettempdir())
        )
        self.last_temp_dirs_cleaned: list[Path] = []
        self.swept_stale_temp_dirs: list[Path] = []

    def sweep_stale_temp_dirs(self) -> list[Path]:
        """Reclaim leftover ephemeral evaluation workspaces from prior crashes/SIGKILLs."""
        removed = sweep_stale_eval_temp_dirs(self.eval_temp_root)
        self.swept_stale_temp_dirs.extend(removed)
        return removed

    def _record_eval_error(
        self,
        *,
        run_id: str,
        failure_category: EvaluationFailureCategory,
        detail: str,
        candidate_id: str | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.sync.append_audit_event(
            run_id,
            {
                "event": "independent_evaluation_error",
                "run_id": run_id,
                "candidate_id": candidate_id,
                "status": "NOT_RUN",
                "failure_category": failure_category.value,
                "detail": detail,
                "log_path": str(log_path) if log_path is not None else None,
            },
        )

    def _validate_eval_config(
        self,
        *,
        run_id: str,
        hidden_dir: Path,
        profile: dict[str, Any],
    ) -> tuple[str, list[dict[str, Any]]]:
        """Validate hidden assets, hidden_test_command, and CI steps before executing candidates."""
        ok_assets, msg_assets = has_hidden_assets(hidden_dir)
        if not ok_assets:
            self._record_eval_error(
                run_id=run_id,
                failure_category=EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
                detail=msg_assets,
            )
            raise EvaluationError(
                msg_assets,
                failure_category=EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
                status="NOT_RUN",
            )

        hidden_cmd = load_hidden_test_command(hidden_dir)
        if not hidden_cmd:
            msg = (
                f"Evaluation config error: hidden_test_command is not configured in "
                f"{hidden_dir / 'eval_config.yaml'}"
            )
            self._record_eval_error(
                run_id=run_id,
                failure_category=EvaluationFailureCategory.CONFIG_ERROR,
                detail=msg,
            )
            raise EvaluationConfigError(msg)

        steps = profile.get("steps")
        if not isinstance(steps, list) or len(steps) == 0:
            msg = "Evaluation config error: CI profile 'steps' is missing or empty"
            self._record_eval_error(
                run_id=run_id,
                failure_category=EvaluationFailureCategory.CONFIG_ERROR,
                detail=msg,
            )
            raise EvaluationConfigError(msg)

        for idx, step in enumerate(steps):
            if not isinstance(step, dict) or not str(step.get("command") or "").strip():
                msg = f"Evaluation config error: CI profile step[{idx}] is missing a valid 'command'"
                self._record_eval_error(
                    run_id=run_id,
                    failure_category=EvaluationFailureCategory.CONFIG_ERROR,
                    detail=msg,
                )
                raise EvaluationConfigError(msg)

        return hidden_cmd, steps

    def evaluate_run(self, run_id: str) -> list[IndependentEvaluationRecord]:
        # H6: Reclaim any leftover ephemeral workspaces before starting evaluation
        swept = self.sweep_stale_temp_dirs()
        if swept:
            self.sync.append_audit_event(
                run_id,
                {
                    "event": "stale_eval_temp_dirs_swept",
                    "run_id": run_id,
                    "removed_dirs": [str(p) for p in swept],
                },
            )

        run = self.db.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.state != RunState.COMPLETED_AGENT_PHASE.value:
            raise RuntimeError(
                f"IndependentEvaluator requires state COMPLETED_AGENT_PHASE, got {run.state}"
            )

        task = self.db.get_task(run.task_id)
        if task is None:
            raise KeyError(f"Task not found: {run.task_id}")

        snapshot_tar = self.snapshots_dir / f"{task.task_id}.tar"
        hidden_dir = Path(task.hidden_eval_dir)
        profile = load_yaml_file(Path(task.gate1_profile_path))

        # H1/H2: Fail explicitly as NOT_RUN / CONFIG_ERROR if hidden assets, hidden_cmd, or CI steps are missing
        hidden_cmd, steps = self._validate_eval_config(
            run_id=run_id,
            hidden_dir=hidden_dir,
            profile=profile,
        )

        candidates = self.db.list_candidates_for_run(run_id)
        targets = [
            c
            for c in candidates
            if c.gate1_passed == 1 and c.disposition in EVALUABLE_DISPOSITIONS
        ]

        results: list[IndependentEvaluationRecord] = []
        extra_paths: list[Path] = []
        failure_categories: dict[str, str] = {}
        selected_verdict = "FAIL"

        for cand in targets:
            existing = self.db.get_independent_evaluation(cand.candidate_id)
            if existing is not None:
                raw_log_path = (existing.evaluator_log_path or "").strip()
                rel_log = Path(raw_log_path) if raw_log_path else None
                if rel_log is None or rel_log.is_absolute():
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Existing independent_evaluation for run {run_id!r}, "
                        f"candidate {cand.candidate_id!r} references invalid evaluator_log_path "
                        f"{existing.evaluator_log_path!r}"
                    )
                log_abs = self.sync.ledger_repo_dir / rel_log
                try:
                    log_abs.resolve().relative_to(self.sync.ledger_repo_dir.resolve())
                except ValueError as exc:
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Existing independent_evaluation for run {run_id!r}, "
                        f"candidate {cand.candidate_id!r} references evaluator_log_path outside "
                        f"ledger_repo: {existing.evaluator_log_path!r}"
                    ) from exc
                if not log_abs.is_file():
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Existing independent_evaluation for run {run_id!r}, "
                        f"candidate {cand.candidate_id!r} references missing evaluator_log_path "
                        f"{existing.evaluator_log_path!r} in {self.sync.ledger_repo_dir}"
                    )
                extra_paths.append(log_abs)
                results.append(existing)
                failure_categories[cand.candidate_id] = (
                    "NONE"
                    if existing.independent_verdict == "PASS"
                    else EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL.value
                )
                if cand.candidate_id == run.selected_candidate_id:
                    selected_verdict = existing.independent_verdict
                continue

            ev_rec, log_path = self._evaluate_candidate(
                run_id=run_id,
                cand=cand,
                snapshot_tar=snapshot_tar,
                hidden_dir=hidden_dir,
                profile=profile,
                hidden_cmd=hidden_cmd,
                steps=steps,
            )
            self.db.insert_independent_evaluation(ev_rec)
            results.append(ev_rec)
            extra_paths.append(log_path)
            failure_categories[cand.candidate_id] = (
                "NONE"
                if ev_rec.independent_verdict == "PASS"
                else EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL.value
            )
            if cand.candidate_id == run.selected_candidate_id:
                selected_verdict = ev_rec.independent_verdict

        # Update claims/<run_id>.json with independent_verdict (SR-08)
        claim_path = self.sync.ledger_repo_dir / "claims" / f"{run_id}.json"
        if claim_path.exists():
            claim_data = json.loads(claim_path.read_text(encoding="utf-8"))
        else:
            claim_data = {
                "schema_version": "claim-v1",
                "run_id": run_id,
                "task_id": task.task_id,
                "arm": run.arm,
                "experiment_freeze_sha256": run.experiment_freeze_sha256,
                "agent_verdict": run.agent_verdict,
                "agent_evidence_ref": run.agent_evidence_ref,
                "selected_candidate_id": run.selected_candidate_id,
                "selected_patch_sha256": None,
                "metrics": {
                    "wall_time_sec": run.wall_time_sec,
                    "gpu_occupancy_sec": run.gpu_occupancy_sec,
                    "cloud_wait_sec": run.cloud_wait_sec,
                    "local_prompt_tokens": run.local_prompt_tokens,
                    "local_completion_tokens": run.local_completion_tokens,
                    "cloud_prompt_tokens": run.cloud_prompt_tokens,
                    "cloud_completion_tokens": run.cloud_completion_tokens,
                    "retry_count": run.retry_count,
                },
                "unresolved_risks": [],
            }
        claim_data["independent_verdict"] = selected_verdict
        updated_claim = self.sync.write_claim_json(run_id, claim_data)
        extra_paths.append(updated_claim)

        self.sync.commit_state_transition(
            run_id,
            new_state=RunState.EVALUATED.value,
            audit_event={
                "event": "independent_evaluation_completed",
                "run_id": run_id,
                "evaluated_candidates": [r.candidate_id for r in results],
                "failure_categories": failure_categories,
                "selected_independent_verdict": selected_verdict,
            },
            extra_paths=extra_paths,
        )
        return results

    def _evaluate_candidate(
        self,
        *,
        run_id: str,
        cand: CandidateRecord,
        snapshot_tar: Path,
        hidden_dir: Path,
        profile: dict[str, Any],
        hidden_cmd: str | None = None,
        steps: list[dict[str, Any]] | None = None,
    ) -> tuple[IndependentEvaluationRecord, Path]:
        patch_abs = self.sync.ledger_repo_dir / cand.patch_path
        patch_bytes = patch_abs.read_bytes()
        actual_sha = hashlib.sha256(patch_bytes).hexdigest()
        if actual_sha != cand.patch_sha256:
            raise RuntimeError(
                f"Patch hash mismatch for {cand.candidate_id}: "
                f"expected {cand.patch_sha256}, found {actual_sha}"
            )

        resolved_hidden_cmd = hidden_cmd if hidden_cmd is not None else load_hidden_test_command(hidden_dir)
        if not resolved_hidden_cmd or not str(resolved_hidden_cmd).strip():
            msg = (
                f"Evaluation config error: hidden_test_command is not configured in "
                f"{hidden_dir / 'eval_config.yaml'}"
            )
            self._record_eval_error(
                run_id=run_id,
                candidate_id=cand.candidate_id,
                failure_category=EvaluationFailureCategory.CONFIG_ERROR,
                detail=msg,
            )
            raise EvaluationConfigError(msg, candidate_id=cand.candidate_id)

        resolved_steps = steps if steps is not None else profile.get("steps")
        if not isinstance(resolved_steps, list) or len(resolved_steps) == 0:
            msg = "Evaluation config error: CI profile 'steps' is missing or empty"
            self._record_eval_error(
                run_id=run_id,
                candidate_id=cand.candidate_id,
                failure_category=EvaluationFailureCategory.CONFIG_ERROR,
                detail=msg,
            )
            raise EvaluationConfigError(msg, candidate_id=cand.candidate_id)

        log_lines: list[str] = [
            f"candidate_id={cand.candidate_id}",
            f"run_id={run_id}",
            f"patch_sha256={actual_sha}",
            f"disposition={cand.disposition}",
        ]
        log_rel = f"audit/eval_{cand.candidate_id}.log"
        log_abs = self.sync.ledger_repo_dir / log_rel

        def _flush_log() -> None:
            log_abs.parent.mkdir(parents=True, exist_ok=True)
            log_abs.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        hidden_passed = 0
        ci_passed = 0
        failure_category: EvaluationFailureCategory | None = None

        self.eval_temp_root.mkdir(parents=True, exist_ok=True)
        tmp_root = Path(
            tempfile.mkdtemp(
                prefix=f"{EVAL_TEMP_PREFIX}{cand.candidate_id}_",
                dir=str(self.eval_temp_root),
            )
        )
        try:
            ws = tmp_root / "ws"
            try:
                materialize_isolated_workspace(snapshot_tar, ws)
            except Exception as exc:
                detail = f"Failed materializing isolated workspace: {exc}"
                log_lines.append("status=NOT_RUN")
                log_lines.append(
                    f"failure_category={EvaluationFailureCategory.ENVIRONMENT_FAILURE.value}"
                )
                log_lines.append(f"detail={detail}")
                _flush_log()
                self._record_eval_error(
                    run_id=run_id,
                    candidate_id=cand.candidate_id,
                    failure_category=EvaluationFailureCategory.ENVIRONMENT_FAILURE,
                    detail=detail,
                    log_path=log_abs,
                )
                raise EvaluationError(
                    detail,
                    failure_category=EvaluationFailureCategory.ENVIRONMENT_FAILURE,
                    status="NOT_RUN",
                    candidate_id=cand.candidate_id,
                    log_path=log_abs,
                ) from exc

            ok_patch, msg_patch = apply_patch_file(ws, patch_abs)
            log_lines.append(f"apply_candidate_patch: ok={ok_patch} msg={msg_patch}")

            if not ok_patch:
                failure_category = EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL
            else:
                ok_hidden, msg_hidden = apply_hidden_assets(ws, hidden_dir)
                log_lines.append(f"apply_hidden_assets: ok={ok_hidden} msg={msg_hidden}")
                if not ok_hidden:
                    log_lines.append("status=NOT_RUN")
                    log_lines.append(
                        f"failure_category={EvaluationFailureCategory.HIDDEN_APPLY_FAILURE.value}"
                    )
                    _flush_log()
                    self._record_eval_error(
                        run_id=run_id,
                        candidate_id=cand.candidate_id,
                        failure_category=EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
                        detail=msg_hidden,
                        log_path=log_abs,
                    )
                    raise EvaluationError(
                        msg_hidden,
                        failure_category=EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
                        status="NOT_RUN",
                        candidate_id=cand.candidate_id,
                        log_path=log_abs,
                    )

                base_env = {
                    str(k): str(v) for k, v in (profile.get("environment") or {}).items()
                }
                c_opts = profile.get("container_options") or {}
                mem_gib = float(c_opts.get("memory_limit_gib", 6.0))
                network = str(c_opts.get("network", "none"))

                # 1. Run Hidden Test command (explicitly required by H2)
                h_res = self.backend.run_command(
                    workdir=ws,
                    command=resolved_hidden_cmd,
                    env=base_env,
                    memory_limit_gib=mem_gib,
                    network=network,
                    nuget_cache_dir=self.nuget_cache_dir,
                )
                log_lines.append(
                    f"hidden_test_cmd: exit={h_res.exit_code} dur={h_res.duration_sec}s"
                )
                if h_res.stderr:
                    log_lines.append(f"hidden_stderr: {h_res.stderr[-1000:]}")

                zero_reason = detect_zero_tests_discovered(h_res)
                if zero_reason is not None:
                    detail = f"NOT_RUN: hidden test command discovered 0 tests: {zero_reason}"
                    log_lines.append("status=NOT_RUN")
                    log_lines.append(
                        f"failure_category={EvaluationFailureCategory.NOT_RUN.value}"
                    )
                    log_lines.append(f"detail={detail}")
                    _flush_log()
                    self._record_eval_error(
                        run_id=run_id,
                        candidate_id=cand.candidate_id,
                        failure_category=EvaluationFailureCategory.NOT_RUN,
                        detail=detail,
                        log_path=log_abs,
                    )
                    raise EvaluationError(
                        detail,
                        failure_category=EvaluationFailureCategory.NOT_RUN,
                        status="NOT_RUN",
                        candidate_id=cand.candidate_id,
                        log_path=log_abs,
                    )

                if h_res.exit_code != 0:
                    h_cat, h_reason = classify_command_failure(h_res)
                    if h_cat == EvaluationFailureCategory.ENVIRONMENT_FAILURE:
                        detail = f"Hidden test environment failure: {h_reason}"
                        log_lines.append("status=NOT_RUN")
                        log_lines.append(f"failure_category={h_cat.value}")
                        log_lines.append(f"detail={detail}")
                        _flush_log()
                        self._record_eval_error(
                            run_id=run_id,
                            candidate_id=cand.candidate_id,
                            failure_category=h_cat,
                            detail=detail,
                            log_path=log_abs,
                        )
                        raise EvaluationError(
                            detail,
                            failure_category=h_cat,
                            status="NOT_RUN",
                            candidate_id=cand.candidate_id,
                            log_path=log_abs,
                        )
                    hidden_passed = 0
                    failure_category = EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL
                else:
                    hidden_passed = 1

                # 2. Run full CI harness steps
                all_ci_ok = True
                for step in resolved_steps:
                    s_env = dict(base_env)
                    for k, v in (step.get("env") or {}).items():
                        s_env[str(k)] = str(v)
                    s_res = self.backend.run_command(
                        workdir=ws,
                        command=str(step["command"]),
                        env=s_env,
                        memory_limit_gib=mem_gib,
                        network=network,
                        nuget_cache_dir=self.nuget_cache_dir,
                    )
                    log_lines.append(
                        f"ci_step[{step['name']}]: exit={s_res.exit_code} dur={s_res.duration_sec}s"
                    )
                    if s_res.exit_code != 0:
                        s_cat, s_reason = classify_command_failure(s_res)
                        if s_cat == EvaluationFailureCategory.ENVIRONMENT_FAILURE:
                            detail = (
                                f"CI step '{step['name']}' environment failure: {s_reason}"
                            )
                            log_lines.append("status=NOT_RUN")
                            log_lines.append(f"failure_category={s_cat.value}")
                            log_lines.append(f"detail={detail}")
                            _flush_log()
                            self._record_eval_error(
                                run_id=run_id,
                                candidate_id=cand.candidate_id,
                                failure_category=s_cat,
                                detail=detail,
                                log_path=log_abs,
                            )
                            raise EvaluationError(
                                detail,
                                failure_category=s_cat,
                                status="NOT_RUN",
                                candidate_id=cand.candidate_id,
                                log_path=log_abs,
                            )
                        all_ci_ok = False
                        failure_category = EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL
                        break
                ci_passed = 1 if all_ci_ok else 0
        finally:
            # AT-03: Ephemeral evaluation workspace MUST be completely deleted immediately
            if tmp_root.exists():
                shutil.rmtree(tmp_root, ignore_errors=False)
            self.last_temp_dirs_cleaned.append(tmp_root)

        verdict = "PASS" if (hidden_passed == 1 and ci_passed == 1) else "FAIL"
        final_cat = (
            "NONE"
            if verdict == "PASS"
            else (failure_category or EvaluationFailureCategory.CANDIDATE_QUALITY_FAIL).value
        )
        log_lines.append("status=EVALUATED")
        log_lines.append(f"failure_category={final_cat}")
        log_lines.append(f"independent_verdict={verdict}")
        _flush_log()

        record = IndependentEvaluationRecord(
            candidate_id=cand.candidate_id,
            run_id=run_id,
            evaluated_patch_sha256=actual_sha,
            hidden_tests_passed=hidden_passed,
            ci_full_harness_passed=ci_passed,
            spec_coverage_score=None,
            minimality_score=None,
            root_cause_score=None,
            independent_verdict=verdict,
            evaluator_log_path=log_rel,
            evaluated_at=utc_now_iso(),
        )
        return record, log_abs


def default_blind_key_path(output_json: Path) -> Path:
    """Return the default separate path for the sealed blind_id <-> candidate_id key table."""
    return output_json.parent / ".sealed_keys" / f"{output_json.stem}.key.json"


def export_blind_rubric_sheet(
    db: SwarmDB,
    output_json: Path,
    *,
    key_output_json: Path | None = None,
) -> list[dict[str, Any]]:
    """Export an opaque blind rubric sheet for scorers and store the mapping key separately.

    H5: The scorer-facing sheet contains ONLY an opaque blind_id and score placeholders.
    candidate_id, arm, patch_path, and independent_verdict are strictly excluded from
    output_json and stored only in the separate admin key file.
    """
    blind_items: list[dict[str, Any]] = []
    key_items: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    for ev in db.list_independent_evaluations():
        cand = db.get_candidate(ev.candidate_id)
        if cand is None:
            continue
        while True:
            blind_id = f"BLIND-{secrets.token_hex(6)}"
            if blind_id not in used_ids:
                used_ids.add(blind_id)
                break
        blind_items.append(
            {
                "blind_id": blind_id,
                "spec_coverage_score": ev.spec_coverage_score,
                "minimality_score": ev.minimality_score,
                "root_cause_score": ev.root_cause_score,
            }
        )
        key_items.append(
            {
                "blind_id": blind_id,
                "candidate_id": cand.candidate_id,
                "run_id": ev.run_id,
                "patch_path": cand.patch_path,
                "evaluated_patch_sha256": ev.evaluated_patch_sha256,
                "independent_verdict": ev.independent_verdict,
            }
        )

    random.SystemRandom().shuffle(blind_items)

    output_json = Path(output_json)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps(blind_items, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    key_path = Path(key_output_json) if key_output_json is not None else default_blind_key_path(output_json)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(
        json.dumps(key_items, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass

    return blind_items


def import_blind_rubric_scores(
    db: SwarmDB,
    scored_sheet_json: Path,
    key_json: Path,
) -> int:
    """Import completed blind rubric scores using the separate sealed mapping key."""
    key_entries = json.loads(Path(key_json).read_text(encoding="utf-8"))
    blind_to_cand: dict[str, str] = {}
    for entry in key_entries:
        blind_to_cand[str(entry["blind_id"])] = str(entry["candidate_id"])

    scored_entries = json.loads(Path(scored_sheet_json).read_text(encoding="utf-8"))
    recorded = 0
    for item in scored_entries:
        blind_id = str(item["blind_id"])
        if blind_id not in blind_to_cand:
            raise KeyError(f"Unknown blind_id in scored rubric sheet: {blind_id}")
        spec_score = item.get("spec_coverage_score")
        min_score = item.get("minimality_score")
        root_score = item.get("root_cause_score")
        if spec_score is None or min_score is None or root_score is None:
            continue
        record_rubric_scores(
            db,
            blind_to_cand[blind_id],
            spec_coverage_score=int(spec_score),
            minimality_score=int(min_score),
            root_cause_score=int(root_score),
        )
        recorded += 1
    return recorded


def record_rubric_scores(
    db: SwarmDB,
    candidate_id: str,
    *,
    spec_coverage_score: int,
    minimality_score: int,
    root_cause_score: int,
) -> None:
    """Record blind rubric scores (0..3 each) onto an existing independent_evaluations row."""
    with db.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE independent_evaluations
            SET spec_coverage_score = ?, minimality_score = ?, root_cause_score = ?
            WHERE candidate_id = ?
            """,
            (spec_coverage_score, minimality_score, root_cause_score, candidate_id),
        )
        if cur.rowcount != 1:
            raise KeyError(f"Independent evaluation not found for candidate: {candidate_id}")
