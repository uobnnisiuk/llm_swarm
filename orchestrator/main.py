"""CLI entrypoint for Swarm Phase 1 Orchestrator (init-db, reconcile, status, run, evaluate, rubric)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from orchestrator.backup_bundle import (
    BackupStatusCode,
    GenerationBackupManager,
    resolve_backup_config,
)
from orchestrator.cloud_review_client import CloudReviewClient, GitHubCLITransport
from orchestrator.config import (
    build_freeze_manifest,
    compute_freeze_manifest_sha256,
    load_experiment_freeze,
    load_node_paths,
)
from orchestrator.db import SwarmDB
from orchestrator.evaluator import (
    EvaluationError,
    IndependentEvaluator,
    export_blind_rubric_sheet,
    import_blind_rubric_scores,
    record_rubric_scores,
)
from orchestrator.execution_backend import LocalSubprocessBackend, create_execution_backend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.leak_tokens import load_forbidden_leak_tokens
from orchestrator.llm_client import StrataHTTPClient
from orchestrator.models import ExecutionMode, ExperimentFreezeConfig, RunState
from orchestrator.scheduler import (
    ExperimentScheduler,
    FreezeManifestMismatchError,
    reconcile_on_startup,
)
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerIntegrityError, LedgerSyncBackup


DEFAULT_EVO_OS_RAM_LIMIT_GIB = 61.4
DEFAULT_OS_RESERVED_RAM_GIB = 21.4
DEFAULT_SAFETY_MARGIN_GIB = 4.0
ALLOWED_GATE1_NETWORKS: tuple[str, ...] = ("none",)


class StartupConfigValidationError(ValueError):
    """Raised when startup configuration violates experimental memory or isolation ceilings."""


def validate_startup_config(
    freeze_cfg: ExperimentFreezeConfig,
    node_paths: Mapping[str, Any],
) -> None:
    """Enforce memory envelope (experimental slot + OS reservation + safety margin <= ceiling)."""
    budgets = freeze_cfg.budgets
    if budgets.strata_host_ram_limit_gib <= 0:
        raise StartupConfigValidationError(
            f"strata_host_ram_limit_gib must be > 0, got {budgets.strata_host_ram_limit_gib}"
        )
    if budgets.container_memory_limit_gib <= 0:
        raise StartupConfigValidationError(
            f"container_memory_limit_gib must be > 0, got {budgets.container_memory_limit_gib}"
        )

    mode_a_cfg = node_paths.get("compute_plane_mode_a") or {}
    os_ram_limit_gib = float(
        mode_a_cfg.get("os_ram_limit_gib", DEFAULT_EVO_OS_RAM_LIMIT_GIB)
    )
    os_reserved_ram_gib = float(
        mode_a_cfg.get("os_reserved_ram_gib", DEFAULT_OS_RESERVED_RAM_GIB)
    )
    safety_margin_gib = float(
        mode_a_cfg.get("safety_margin_gib", DEFAULT_SAFETY_MARGIN_GIB)
    )

    if os_ram_limit_gib <= 0:
        raise StartupConfigValidationError(
            f"compute_plane_mode_a.os_ram_limit_gib must be > 0, got {os_ram_limit_gib}"
        )
    if os_reserved_ram_gib < DEFAULT_OS_RESERVED_RAM_GIB:
        raise StartupConfigValidationError(
            f"compute_plane_mode_a.os_reserved_ram_gib ({os_reserved_ram_gib} GiB) "
            f"must be >= {DEFAULT_OS_RESERVED_RAM_GIB} GiB"
        )
    if safety_margin_gib < DEFAULT_SAFETY_MARGIN_GIB:
        raise StartupConfigValidationError(
            f"compute_plane_mode_a.safety_margin_gib ({safety_margin_gib} GiB) "
            f"must be >= {DEFAULT_SAFETY_MARGIN_GIB} GiB"
        )

    if freeze_cfg.execution_mode == ExecutionMode.MODE_A_EVO:
        total_required = (
            budgets.strata_host_ram_limit_gib
            + budgets.container_memory_limit_gib
            + os_reserved_ram_gib
            + safety_margin_gib
        )
        if round(total_required, 6) > round(os_ram_limit_gib, 6):
            raise StartupConfigValidationError(
                "Memory budget exceeds EVO-X3 ceiling in MODE_A_EVO: "
                f"strata({budgets.strata_host_ram_limit_gib}) + "
                f"container({budgets.container_memory_limit_gib}) + "
                f"os_reserved({os_reserved_ram_gib}) + "
                f"margin({safety_margin_gib}) = {total_required:.2f} GiB > "
                f"os_ram_limit_gib({os_ram_limit_gib:.2f} GiB)"
            )
    elif freeze_cfg.execution_mode == ExecutionMode.MODE_B_K8_BUILD_SPLIT:
        evo_required = (
            budgets.strata_host_ram_limit_gib
            + os_reserved_ram_gib
            + safety_margin_gib
        )
        if round(evo_required, 6) > round(os_ram_limit_gib, 6):
            raise StartupConfigValidationError(
                "Memory budget exceeds EVO-X3 ceiling in MODE_B_K8_BUILD_SPLIT: "
                f"strata({budgets.strata_host_ram_limit_gib}) + "
                f"os_reserved({os_reserved_ram_gib}) + "
                f"margin({safety_margin_gib}) = {evo_required:.2f} GiB > "
                f"os_ram_limit_gib({os_ram_limit_gib:.2f} GiB)"
            )
        mode_b_cfg = node_paths.get("compute_plane_mode_b") or {}
        if mode_b_cfg.get("os_ram_limit_gib") is not None:
            k8_limit = float(mode_b_cfg["os_ram_limit_gib"])
            k8_reserved = float(mode_b_cfg.get("os_reserved_ram_gib", 0.0))
            k8_margin = float(mode_b_cfg.get("safety_margin_gib", DEFAULT_SAFETY_MARGIN_GIB))
            k8_required = budgets.container_memory_limit_gib + k8_reserved + k8_margin
            if round(k8_required, 6) > round(k8_limit, 6):
                raise StartupConfigValidationError(
                    "Container memory budget exceeds Mode B node ceiling: "
                    f"container({budgets.container_memory_limit_gib}) + "
                    f"os_reserved({k8_reserved}) + margin({k8_margin}) = {k8_required:.2f} GiB > "
                    f"os_ram_limit_gib({k8_limit:.2f} GiB)"
                )


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm Phase 1 Orchestrator CLI")
    parser.add_argument("--freeze-config", type=Path, required=True)
    parser.add_argument("--node-paths", type=Path, required=True)

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Initialize SQLite WAL DB and Git ledger_repo")
    sub.add_parser("reconcile", help="Run Fail-Closed integrity check and crash recovery")
    sub.add_parser("status", help="Print JSON summary of runs and backup state")
    backup_p = sub.add_parser(
        "backup",
        help="Create and transfer a same-generation backup bundle with receipt confirmation",
    )
    backup_p.add_argument(
        "--status-only",
        action="store_true",
        help="Print backup confirmation and untransferred generation delta without transferring",
    )
    run_p = sub.add_parser("run", help="Reconcile and execute all queued runs")
    run_p.add_argument("--task-id", action="append", default=[], help="Optional task IDs to enqueue")

    eval_p = sub.add_parser(
        "evaluate",
        help="Run IndependentEvaluator on COMPLETED_AGENT_PHASE runs",
    )
    eval_p.add_argument(
        "--run-id",
        action="append",
        default=[],
        help="Specific run ID(s) to evaluate (defaults to all COMPLETED_AGENT_PHASE runs)",
    )
    eval_p.add_argument(
        "--backend",
        choices=["config", "local-subprocess"],
        default="config",
        help="Execution backend for independent evaluation (default: config)",
    )
    eval_p.add_argument(
        "--eval-temp-root",
        type=Path,
        default=None,
        help="Optional root directory for ephemeral evaluation workspaces",
    )
    eval_p.add_argument(
        "--export-blind-sheet",
        type=Path,
        default=None,
        help="Optional output path to export blind rubric sheet after evaluation",
    )
    eval_p.add_argument(
        "--blind-key-output",
        type=Path,
        default=None,
        help="Optional separate path for the sealed blind_id mapping key",
    )

    exp_rubric_p = sub.add_parser(
        "export-rubric",
        help="Export anonymized blind rubric sheet (and separate sealed mapping key)",
    )
    exp_rubric_p.add_argument("--output", type=Path, required=True)
    exp_rubric_p.add_argument("--key-output", type=Path, default=None)

    rec_rubric_p = sub.add_parser(
        "record-rubric",
        help="Collect blind rubric scores from a scored sheet or for a single candidate",
    )
    rec_rubric_p.add_argument("--scored-sheet", type=Path, default=None)
    rec_rubric_p.add_argument("--key-file", type=Path, default=None)
    rec_rubric_p.add_argument("--candidate-id", default=None)
    rec_rubric_p.add_argument("--spec-coverage", type=int, default=None)
    rec_rubric_p.add_argument("--minimality", type=int, default=None)
    rec_rubric_p.add_argument("--root-cause", type=int, default=None)

    args = parser.parse_args(argv)
    freeze_cfg = load_experiment_freeze(args.freeze_config)
    node_paths = load_node_paths(args.node_paths)

    if args.command in ("run", "evaluate"):
        try:
            validate_startup_config(freeze_cfg, node_paths)
        except StartupConfigValidationError as exc:
            print(f"CONFIG_VALIDATION_ERROR: {exc}", file=sys.stderr)
            return 24

    cp = node_paths["control_plane"]
    gw = node_paths.get("gateway_and_backup", {})
    backup_cfg = resolve_backup_config(node_paths)
    db = SwarmDB(Path(cp["db_path"]))
    sync = LedgerSyncBackup(
        Path(cp["ledger_repo_dir"]),
        db,
        mirror_git_remote=backup_cfg["backup_git_mirror_remote"],
        sqlite_backup_dir=None,
    )
    backup_mgr = GenerationBackupManager(
        db=db,
        ledger_repo_dir=Path(cp["ledger_repo_dir"]),
        staging_dir=backup_cfg["backup_staging_dir"],
        backup_target=backup_cfg["backup_sqlite_rsync_target"],
        mirror_git_remote=backup_cfg["backup_git_mirror_remote"],
    )

    try:
        if args.command == "init-db":
            db.initialize()
            sync.ensure_ledger_repo()
            print(json.dumps({"status": "initialized", "db_path": str(db.db_path)}))
            return 0

        if args.command == "reconcile":
            db.initialize()
            report = reconcile_on_startup(db, sync)
            print(
                json.dumps(
                    {
                        "status": "reconciled",
                        "checked_git_shas": len(report.checked_git_shas),
                        "recovered_runs": report.recovered_runs,
                        "pending_external_ops": report.pending_external_ops,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "status":
            db.initialize()
            runs = [
                {
                    "run_id": r.run_id,
                    "task_id": r.task_id,
                    "arm": r.arm,
                    "state": r.state,
                    "agent_verdict": r.agent_verdict,
                    "retry_count": r.retry_count,
                }
                for r in db.list_runs()
            ]
            print(
                json.dumps(
                    {"runs": runs, "backup": backup_mgr.get_backup_status().to_dict()},
                    indent=2,
                )
            )
            return 0

        if args.command == "backup":
            db.initialize()
            if args.status_only:
                print(json.dumps(backup_mgr.get_backup_status().to_dict(), indent=2))
                return 0
            sync.verify_integrity_fail_closed()
            protected_file = Path(cp["protected_paths_file"])
            freeze_manifest = build_freeze_manifest(
                args.freeze_config,
                protected_file,
                node_paths_file=args.node_paths,
            )
            result = backup_mgr.create_and_transfer_bundle(
                freeze_manifest=freeze_manifest,
            )
            print(
                json.dumps(
                    {
                        "result": result.to_dict(),
                        "backup": backup_mgr.get_backup_status().to_dict(),
                    },
                    indent=2,
                )
            )
            if result.status == BackupStatusCode.NOT_CONFIGURED.value:
                return 3
            return 0 if result.confirmed else 23

        if args.command == "run":
            db.initialize()
            try:
                tokens = load_forbidden_leak_tokens()
            except ValueError as exc:
                print(f"FORBIDDEN_TOKEN_CONFIG_ERROR: {exc}", file=sys.stderr)
                return 25
            forbidden_terms = tuple(tokens or ())
            protected_file = Path(cp["protected_paths_file"])
            mode_key = (
                "compute_plane_mode_a"
                if freeze_cfg.execution_mode.value == "MODE_A_EVO"
                else "compute_plane_mode_b"
            )
            compute_cfg = node_paths[mode_key]
            snapshots_dir = Path(compute_cfg["snapshots_dir"])
            tasks_by_id = {t.task_id: t for t in db.list_tasks()}
            target_task_ids = (
                list(args.task_id) if args.task_id else sorted(tasks_by_id.keys())
            )
            snapshot_refs: dict[str, Path | str] = {}
            spec_paths: dict[str, Path] = {}
            gate_profile_paths: dict[str, Path] = {}
            planned_runs: list[dict[str, str]] = []
            for tid in target_task_ids:
                task = tasks_by_id.get(tid)
                if task is not None:
                    snap_tar = snapshots_dir / f"{task.task_id}.tar"
                    snapshot_refs[task.task_id] = (
                        snap_tar if snap_tar.is_file() else task.snapshot_sha
                    )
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
                            "run_id": f"run-{tid.lower()}-{short_arm}",
                            "task_id": tid,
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
            freeze_manifest = build_freeze_manifest(
                args.freeze_config,
                protected_file,
                node_paths_file=args.node_paths,
                snapshot_refs=snapshot_refs,
                spec_paths=spec_paths,
                gate_profile_paths=gate_profile_paths,
                prompt_template_paths=prompt_paths,
                rubric_paths=rubric_paths,
                planned_runs=planned_runs,
            )
            freeze_sha = compute_freeze_manifest_sha256(freeze_manifest)
            backend = create_execution_backend(
                freeze_cfg.execution_mode, node_paths, freeze_cfg.budgets
            )
            gate1 = Gate1Runner(
                backend,
                protected_file,
                nuget_cache_dir=Path(compute_cfg["nuget_cache_dir"])
                if compute_cfg.get("nuget_cache_dir")
                else None,
                max_memory_limit_gib=freeze_cfg.budgets.container_memory_limit_gib,
                allowed_networks=ALLOWED_GATE1_NETWORKS,
            )
            mode_a_cfg = node_paths["compute_plane_mode_a"]
            llm = StrataHTTPClient(
                endpoint=str(mode_a_cfg["strata_endpoint"]),
                model_id=str(mode_a_cfg.get("strata_model_id", "qwen4-35b-a3b-q4_k_m")),
                forbidden_terms=forbidden_terms,
            )
            cloud_client = None
            if gw.get("isolated_github_repo"):
                transport = GitHubCLITransport(str(gw["isolated_github_repo"]))
                cloud_client = CloudReviewClient(
                    db,
                    transport,
                    Path(cp["ledger_repo_dir"]),
                    review_label=str(gw.get("review_request_label", "swarm-review-requested")),
                )
            sm = RunStateMachine(
                db=db,
                sync_backup=sync,
                freeze_cfg=freeze_cfg,
                llm_client=llm,
                gate1_runner=gate1,
                workdirs_root=Path(compute_cfg["workdirs_root"]),
                snapshots_dir=Path(compute_cfg["snapshots_dir"]),
                cloud_client=cloud_client,
                forbidden_terms=forbidden_terms,
            )
            sched = ExperimentScheduler(
                db=db,
                sync=sync,
                freeze_cfg=freeze_cfg,
                freeze_sha256=freeze_sha,
                state_machine=sm,
            )
            if args.task_id:
                sched.enqueue_matrix(args.task_id)
            done = sched.run_all_queued()
            print(
                json.dumps(
                    {"completed_runs": [r.run_id for r in done]},
                    indent=2,
                )
            )
            return 0

        if args.command == "evaluate":
            db.initialize()
            sync.verify_integrity_fail_closed()
            mode_key = (
                "compute_plane_mode_a"
                if freeze_cfg.execution_mode.value == "MODE_A_EVO"
                else "compute_plane_mode_b"
            )
            compute_cfg = node_paths[mode_key]
            if args.backend == "local-subprocess":
                backend = LocalSubprocessBackend(mode_name=freeze_cfg.execution_mode.value)
            else:
                backend = create_execution_backend(
                    freeze_cfg.execution_mode, node_paths, freeze_cfg.budgets
                )
            evaluator = IndependentEvaluator(
                db=db,
                sync_backup=sync,
                backend=backend,
                snapshots_dir=Path(compute_cfg["snapshots_dir"]),
                nuget_cache_dir=Path(compute_cfg["nuget_cache_dir"])
                if compute_cfg.get("nuget_cache_dir")
                else None,
                eval_temp_root=args.eval_temp_root,
            )
            target_run_ids = (
                list(args.run_id)
                if args.run_id
                else [
                    r.run_id
                    for r in db.list_runs(state=RunState.COMPLETED_AGENT_PHASE.value)
                ]
            )
            evaluated_candidates: list[str] = []
            for rid in target_run_ids:
                recs = evaluator.evaluate_run(rid)
                evaluated_candidates.extend(r.candidate_id for r in recs)

            payload: dict[str, object] = {
                "evaluated_runs": target_run_ids,
                "evaluated_candidates": evaluated_candidates,
                "swept_stale_temp_dirs": [str(p) for p in evaluator.swept_stale_temp_dirs],
            }
            if args.export_blind_sheet is not None:
                items = export_blind_rubric_sheet(
                    db,
                    args.export_blind_sheet,
                    key_output_json=args.blind_key_output,
                )
                payload["blind_sheet_path"] = str(args.export_blind_sheet)
                payload["blind_sheet_count"] = len(items)
            print(json.dumps(payload, indent=2))
            return 0

        if args.command == "export-rubric":
            db.initialize()
            items = export_blind_rubric_sheet(
                db,
                args.output,
                key_output_json=args.key_output,
            )
            print(
                json.dumps(
                    {
                        "exported_count": len(items),
                        "output": str(args.output),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "record-rubric":
            db.initialize()
            if args.scored_sheet is not None:
                if args.key_file is None:
                    print(
                        "ERROR: --key-file is required when using --scored-sheet",
                        file=sys.stderr,
                    )
                    return 2
                recorded = import_blind_rubric_scores(db, args.scored_sheet, args.key_file)
                print(json.dumps({"recorded_count": recorded}, indent=2))
                return 0
            if (
                args.candidate_id is not None
                and args.spec_coverage is not None
                and args.minimality is not None
                and args.root_cause is not None
            ):
                record_rubric_scores(
                    db,
                    args.candidate_id,
                    spec_coverage_score=args.spec_coverage,
                    minimality_score=args.minimality,
                    root_cause_score=args.root_cause,
                )
                print(json.dumps({"recorded_count": 1, "candidate_id": args.candidate_id}, indent=2))
                return 0
            print(
                "ERROR: provide either (--scored-sheet and --key-file) or "
                "(--candidate-id, --spec-coverage, --minimality, --root-cause)",
                file=sys.stderr,
            )
            return 2
    except LedgerIntegrityError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 20
    except EvaluationError as exc:
        print(
            f"EVALUATION_ERROR [{exc.status}/{exc.failure_category.value}]: {exc}",
            file=sys.stderr,
        )
        return 21
    except FreezeManifestMismatchError as exc:
        print(f"FREEZE_MISMATCH_ERROR: {exc}", file=sys.stderr)
        return 22
    except StartupConfigValidationError as exc:
        print(f"CONFIG_VALIDATION_ERROR: {exc}", file=sys.stderr)
        return 24
    finally:
        db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
