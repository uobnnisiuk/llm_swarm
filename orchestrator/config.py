"""Configuration loading, validation, production-safety guards, and freeze hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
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
    TaskRecord,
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


FREEZE_MANIFEST_VERSION = "freeze-manifest-v1"

DEFAULT_RUBRIC_DEFINITION: dict[str, Any] = {
    "version": "rubric-v1",
    "dimensions": [
        {"name": "spec_coverage_score", "min": 0, "max": 3},
        {"name": "minimality_score", "min": 0, "max": 3},
        {"name": "root_cause_score", "min": 0, "max": 3},
    ],
    "independent_verdict_rule": "PASS iff hidden_tests_passed == 1 and ci_full_harness_passed == 1",
}

DEFAULT_DECISION_RULES: dict[str, Any] = {
    "version": "decision-rules-v1",
    "accepted_verdict": "CLAIMED_VERIFIED",
    "false_acceptance_definition": "independent_FAIL / independently_evaluated_accepted",
    "excessive_rejection_definition": "independent_PASS / independently_evaluated_eligible_rejected",
    "fn_eligible_dispositions": ["DISCARDED_BY_SELECTOR", "REJECTED_BY_GATE2"],
    "lost_solution_rule": "eligible_rejected_independent_pass and not final_selected_independent_pass",
    "fail_closed_on_freeze_mismatch": True,
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_file_entry(path: Path, label: str | None = None) -> dict[str, str]:
    p = Path(path)
    return {
        "label": label if label is not None else p.name,
        "sha256": _sha256_bytes(p.read_bytes()),
    }


def _normalize_file_entries(
    paths: Sequence[Path] | Mapping[str, Path] | None,
) -> list[dict[str, str]]:
    if not paths:
        return []
    if isinstance(paths, Mapping):
        return [
            _hash_file_entry(Path(p), label=str(k))
            for k, p in sorted(paths.items(), key=lambda kv: str(kv[0]))
        ]
    path_list = [Path(p) for p in paths]
    name_counts: dict[str, int] = {}
    for p in path_list:
        name_counts[p.name] = name_counts.get(p.name, 0) + 1
    entries = [
        _hash_file_entry(p, label=p.as_posix() if name_counts[p.name] > 1 else p.name)
        for p in path_list
    ]
    return sorted(entries, key=lambda e: (e["label"], e["sha256"]))


def _normalize_snapshot_refs(
    snapshot_refs: Sequence[Path | str] | Mapping[str, Path | str] | None,
) -> list[dict[str, str]]:
    if not snapshot_refs:
        return []
    entries: list[dict[str, str]] = []
    if isinstance(snapshot_refs, Mapping):
        items = sorted(snapshot_refs.items(), key=lambda kv: str(kv[0]))
        for label, ref in items:
            if isinstance(ref, Path) and ref.is_file():
                entries.append(
                    {
                        "label": str(label),
                        "kind": "file",
                        "sha256": _sha256_bytes(ref.read_bytes()),
                    }
                )
            else:
                entries.append(
                    {
                        "label": str(label),
                        "kind": "ref",
                        "ref": str(ref),
                    }
                )
    else:
        for ref in snapshot_refs:
            if isinstance(ref, Path) and ref.is_file():
                entries.append(
                    {
                        "label": ref.name,
                        "kind": "file",
                        "sha256": _sha256_bytes(ref.read_bytes()),
                    }
                )
            else:
                text = str(ref)
                entries.append(
                    {
                        "label": text,
                        "kind": "ref",
                        "ref": text,
                    }
                )
    return sorted(
        entries,
        key=lambda e: (e["label"], e["kind"], e.get("sha256", ""), e.get("ref", "")),
    )


def _normalize_planned_runs(
    planned_runs: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, str]]:
    if not planned_runs:
        return []
    normalized = [
        {str(k): str(v) for k, v in sorted(item.items(), key=lambda kv: str(kv[0]))}
        for item in planned_runs
    ]
    return sorted(
        normalized,
        key=lambda item: (
            item.get("run_id", ""),
            item.get("task_id", ""),
            item.get("arm", ""),
        ),
    )


def build_freeze_manifest(
    freeze_yaml_path: Path,
    protected_paths_file: Path,
    *,
    node_paths_file: Path | None = None,
    snapshot_refs: Sequence[Path | str] | Mapping[str, Path | str] | None = None,
    spec_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    gate_profile_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    prompt_template_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    prompt_texts: Mapping[str, str] | None = None,
    rubric_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    rubric_definition: Mapping[str, Any] | None = None,
    planned_runs: Sequence[Mapping[str, Any]] | None = None,
    decision_rules: Mapping[str, Any] | None = None,
    manifest_version: str = FREEZE_MANIFEST_VERSION,
) -> dict[str, Any]:
    """Build a versioned experiment freeze manifest covering config, assets, prompts, rubric, and rules."""
    freeze_raw = load_yaml_file(Path(freeze_yaml_path))
    node_and_model: dict[str, Any] | None = None
    if node_paths_file is not None:
        node_cfg = load_node_paths(Path(node_paths_file))
        node_and_model = {
            "file": _hash_file_entry(Path(node_paths_file)),
            "execution_mode": str(freeze_raw.get("execution_mode", "")),
            "compute_plane_mode_a": node_cfg.get("compute_plane_mode_a", {}),
            "compute_plane_mode_b": node_cfg.get("compute_plane_mode_b", {}),
        }

    prompt_text_entries = [
        {
            "label": str(k),
            "sha256": _sha256_bytes(str(v).encode("utf-8")),
        }
        for k, v in sorted((prompt_texts or {}).items(), key=lambda kv: str(kv[0]))
    ]

    rubric_file_entries = _normalize_file_entries(rubric_paths)
    effective_rubric_def: dict[str, Any] | None
    if rubric_definition is not None:
        effective_rubric_def = dict(rubric_definition)
    elif not rubric_file_entries:
        effective_rubric_def = dict(DEFAULT_RUBRIC_DEFINITION)
    else:
        effective_rubric_def = None

    merged_decision_rules: dict[str, Any] = dict(DEFAULT_DECISION_RULES)
    merged_decision_rules["execution_mode"] = freeze_raw.get("execution_mode")
    merged_decision_rules["arms_enabled"] = list(freeze_raw.get("arms_enabled") or [])
    merged_decision_rules["budgets"] = freeze_raw.get("budgets", {})
    merged_decision_rules["cloud_review"] = freeze_raw.get("cloud_review", {})
    merged_decision_rules["backup_policy"] = freeze_raw.get("backup_policy", {})
    if decision_rules:
        merged_decision_rules.update(dict(decision_rules))

    return {
        "manifest_version": manifest_version,
        "freeze_version": str(freeze_raw.get("freeze_version", "")),
        "config": {
            "freeze_config": _hash_file_entry(Path(freeze_yaml_path)),
            "protected_paths": _hash_file_entry(Path(protected_paths_file)),
        },
        "node_and_model_config": node_and_model,
        "source_snapshots": _normalize_snapshot_refs(snapshot_refs),
        "specs": _normalize_file_entries(spec_paths),
        "gate_profiles": _normalize_file_entries(gate_profile_paths),
        "prompts": {
            "files": _normalize_file_entries(prompt_template_paths),
            "inline": prompt_text_entries,
        },
        "rubric": {
            "files": rubric_file_entries,
            "definition": effective_rubric_def,
        },
        "planned_runs": _normalize_planned_runs(planned_runs),
        "decision_rules": merged_decision_rules,
    }


def compute_freeze_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a versioned freeze manifest."""
    canonical = json.dumps(
        manifest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_registered_tasks_freeze_manifest(
    freeze_yaml_path: Path,
    node_paths_file: Path,
    *,
    freeze_cfg: ExperimentFreezeConfig,
    node_paths: Mapping[str, Any],
    tasks: Sequence[TaskRecord],
) -> dict[str, Any]:
    """Assemble the canonical freeze manifest from all registered tasks and freeze inputs.

    The resulting manifest is strictly a function of frozen experiment inputs
    (all registered tasks in the DB, configs, prompts, rubric, and planned runs)
    and never depends on CLI invocation options such as ``--task-id`` or the
    subcommand name (``run`` vs ``backup``).
    """
    cp = node_paths["control_plane"]
    protected_file = Path(cp["protected_paths_file"])
    mode_key = (
        "compute_plane_mode_a"
        if freeze_cfg.execution_mode.value == "MODE_A_EVO"
        else "compute_plane_mode_b"
    )
    compute_cfg = node_paths.get(mode_key) or {}
    snapshots_dir_raw = compute_cfg.get("snapshots_dir")
    snapshots_dir = Path(snapshots_dir_raw) if snapshots_dir_raw else None

    sorted_tasks = sorted(tasks, key=lambda t: t.task_id)
    snapshot_refs: dict[str, Path | str] = {}
    spec_paths: dict[str, Path] = {}
    gate_profile_paths: dict[str, Path] = {}
    planned_runs: list[dict[str, str]] = []
    for task in sorted_tasks:
        if snapshots_dir is not None:
            snap_tar = snapshots_dir / f"{task.task_id}.tar"
            snapshot_refs[task.task_id] = (
                snap_tar if snap_tar.is_file() else task.snapshot_sha
            )
        else:
            snapshot_refs[task.task_id] = task.snapshot_sha
        spec_p = Path(task.spec_path)
        if spec_p.is_file():
            spec_paths[task.task_id] = spec_p
        prof_p = Path(task.gate1_profile_path)
        if prof_p.is_file():
            gate_profile_paths[task.task_id] = prof_p
        for arm in freeze_cfg.arms_enabled:
            short_arm = arm.value.split("_")[0].lower()
            planned_runs.append(
                {
                    "run_id": f"run-{task.task_id.lower()}-{short_arm}",
                    "task_id": task.task_id,
                    "arm": arm.value,
                }
            )

    prompt_paths: list[Path] = []
    if cp.get("prompts_dir"):
        p_dir = Path(cp["prompts_dir"])
        if p_dir.is_dir():
            prompt_paths = sorted(p for p in p_dir.rglob("*") if p.is_file())
    rubric_paths: list[Path] = []
    if cp.get("rubric_file"):
        r_file = Path(cp["rubric_file"])
        if r_file.is_file():
            rubric_paths = [r_file]

    return build_freeze_manifest(
        freeze_yaml_path,
        protected_file,
        node_paths_file=node_paths_file,
        snapshot_refs=snapshot_refs,
        spec_paths=spec_paths,
        gate_profile_paths=gate_profile_paths,
        prompt_template_paths=prompt_paths,
        rubric_paths=rubric_paths,
        planned_runs=planned_runs,
    )


def compute_experiment_freeze_sha256(
    freeze_yaml_path: Path,
    protected_paths_file: Path,
    prompt_template_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    *,
    node_paths_file: Path | None = None,
    snapshot_refs: Sequence[Path | str] | Mapping[str, Path | str] | None = None,
    spec_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    gate_profile_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    prompt_texts: Mapping[str, str] | None = None,
    rubric_paths: Sequence[Path] | Mapping[str, Path] | None = None,
    rubric_definition: Mapping[str, Any] | None = None,
    planned_runs: Sequence[Mapping[str, Any]] | None = None,
    decision_rules: Mapping[str, Any] | None = None,
    manifest_version: str = FREEZE_MANIFEST_VERSION,
) -> str:
    """Compute canonical freeze SHA-256 over the versioned experiment freeze manifest."""
    manifest = build_freeze_manifest(
        freeze_yaml_path,
        protected_paths_file,
        node_paths_file=node_paths_file,
        snapshot_refs=snapshot_refs,
        spec_paths=spec_paths,
        gate_profile_paths=gate_profile_paths,
        prompt_template_paths=prompt_template_paths,
        prompt_texts=prompt_texts,
        rubric_paths=rubric_paths,
        rubric_definition=rubric_definition,
        planned_runs=planned_runs,
        decision_rules=decision_rules,
        manifest_version=manifest_version,
    )
    return compute_freeze_manifest_sha256(manifest)
