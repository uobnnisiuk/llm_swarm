"""Configuration loading, validation, production-safety guards, and freeze hashing."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml

from orchestrator.models import (
    Arm,
    BudgetsConfig,
    CloudReviewConfig,
    ExecutionMode,
    ExperimentFreezeConfig,
    FORBIDDEN_PRODUCTION_REPOS,
)


class ProductionInterferenceError(RuntimeError):
    """Raised when configuration references the forbidden production repository."""


def assert_not_production_repo(target: str | None) -> None:
    """Enforce AT-01 / AGENTS.md 2.2.1: never target uobnnisiuk/footprint-sim."""
    if not target:
        return
    normalized = target.strip().lower()
    for forbidden in FORBIDDEN_PRODUCTION_REPOS:
        if forbidden in normalized:
            raise ProductionInterferenceError(
                f"Forbidden production repository reference detected: {target!r}"
            )


def load_yaml_file(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping in {path}")
    return data


def load_experiment_freeze(path: Path) -> ExperimentFreezeConfig:
    raw = load_yaml_file(path)
    mode = ExecutionMode(raw["execution_mode"])
    arms = [Arm(a) for a in raw["arms_enabled"]]
    b = raw.get("budgets", {})
    budgets = BudgetsConfig(
        max_wall_time_per_run_sec=float(b.get("max_wall_time_per_run_sec", 1800.0)),
        max_retries_per_run=int(b.get("max_retries_per_run", 4)),
        max_same_error_hash_repeats=int(b.get("max_same_error_hash_repeats", 2)),
        parallel_slots_g3_g4=int(b.get("parallel_slots_g3_g4", 2)),
        cloud_review_timeout_sec=float(b.get("cloud_review_timeout_sec", 900.0)),
        container_memory_limit_gib=float(b.get("container_memory_limit_gib", 6.0)),
        strata_host_ram_limit_gib=float(b.get("strata_host_ram_limit_gib", 30.0)),
    )
    if budgets.strata_host_ram_limit_gib + budgets.container_memory_limit_gib > 61.4:
        raise ValueError(
            "Configured Strata + container memory exceeds EVO-X3 61.4 GiB OS RAM ceiling"
        )
    cr = raw.get("cloud_review", {})
    cloud_review = CloudReviewConfig(
        require_exact_patch_sha256=bool(cr.get("require_exact_patch_sha256", True)),
        max_format_repair_requests=int(cr.get("max_format_repair_requests", 2)),
        poll_interval_sec=float(cr.get("poll_interval_sec", 15.0)),
    )
    if not cloud_review.require_exact_patch_sha256:
        raise ValueError("require_exact_patch_sha256 MUST remain true per DESIGN.md 6.2")
    backup_mode = str(raw.get("backup_policy", {}).get("mode", "SYNC_ON_STATE_COMMIT"))
    return ExperimentFreezeConfig(
        freeze_version=str(raw["freeze_version"]),
        execution_mode=mode,
        arms_enabled=arms,
        budgets=budgets,
        cloud_review=cloud_review,
        backup_policy_mode=backup_mode,
        raw=raw,
    )


def load_node_paths(path: Path) -> dict[str, Any]:
    raw = load_yaml_file(path)
    gw = raw.get("gateway_and_backup", {})
    assert_not_production_repo(gw.get("isolated_github_repo"))
    assert_not_production_repo(gw.get("backup_git_mirror_remote"))
    return raw


def load_protected_patterns(path: Path) -> list[str]:
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.append(stripped)
    return patterns


def compute_experiment_freeze_sha256(
    freeze_yaml_path: Path,
    protected_paths_file: Path,
    prompt_template_paths: list[Path] | None = None,
) -> str:
    """Compute canonical freeze SHA-256 per EXPERIMENT_PROTOCOL.md Section 5."""
    h = hashlib.sha256()
    paths = [freeze_yaml_path, protected_paths_file]
    if prompt_template_paths:
        paths.extend(sorted(prompt_template_paths, key=lambda p: p.name))
    for p in paths:
        h.update(p.name.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()
