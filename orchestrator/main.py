"""CLI entrypoint for Swarm Phase 1 Orchestrator (init-db, reconcile, status, run)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from orchestrator.cloud_review_client import CloudReviewClient, GitHubCLITransport
from orchestrator.config import (
    compute_experiment_freeze_sha256,
    load_experiment_freeze,
    load_node_paths,
)
from orchestrator.db import SwarmDB
from orchestrator.execution_backend import create_execution_backend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.llm_client import StrataHTTPClient
from orchestrator.scheduler import ExperimentScheduler, reconcile_on_startup
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerIntegrityError, LedgerSyncBackup


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm Phase 1 Orchestrator CLI")
    parser.add_argument("--freeze-config", type=Path, required=True)
    parser.add_argument("--node-paths", type=Path, required=True)

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Initialize SQLite WAL DB and Git ledger_repo")
    sub.add_parser("reconcile", help="Run Fail-Closed integrity check and crash recovery")
    sub.add_parser("status", help="Print JSON summary of runs")
    run_p = sub.add_parser("run", help="Reconcile and execute all queued runs")
    run_p.add_argument("--task-id", action="append", default=[], help="Optional task IDs to enqueue")

    args = parser.parse_args(argv)
    freeze_cfg = load_experiment_freeze(args.freeze_config)
    node_paths = load_node_paths(args.node_paths)

    cp = node_paths["control_plane"]
    gw = node_paths.get("gateway_and_backup", {})
    db = SwarmDB(Path(cp["db_path"]))
    sync = LedgerSyncBackup(
        Path(cp["ledger_repo_dir"]),
        db,
        mirror_git_remote=gw.get("backup_git_mirror_remote") or None,
        sqlite_backup_dir=Path(gw["backup_sqlite_local_dir"])
        if gw.get("backup_sqlite_local_dir")
        else None,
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
            print(json.dumps({"runs": runs}, indent=2))
            return 0

        if args.command == "run":
            db.initialize()
            protected_file = Path(cp["protected_paths_file"])
            freeze_sha = compute_experiment_freeze_sha256(args.freeze_config, protected_file)
            backend = create_execution_backend(
                freeze_cfg.execution_mode, node_paths, freeze_cfg.budgets
            )
            mode_key = (
                "compute_plane_mode_a"
                if freeze_cfg.execution_mode.value == "MODE_A_EVO"
                else "compute_plane_mode_b"
            )
            compute_cfg = node_paths[mode_key]
            gate1 = Gate1Runner(
                backend,
                protected_file,
                nuget_cache_dir=Path(compute_cfg["nuget_cache_dir"])
                if compute_cfg.get("nuget_cache_dir")
                else None,
            )
            mode_a_cfg = node_paths["compute_plane_mode_a"]
            llm = StrataHTTPClient(
                endpoint=str(mode_a_cfg["strata_endpoint"]),
                model_id=str(mode_a_cfg.get("strata_model_id", "qwen4-35b-a3b-q4_k_m")),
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
    except LedgerIntegrityError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 20
    finally:
        db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
