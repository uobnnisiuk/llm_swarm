"""SWARM-ADV-9 tests: freeze manifest invariance across CLI invocation modes (run / resume / backup)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import yaml

from orchestrator.backup_bundle import (
    BackupResult,
    BackupStatusCode,
    GenerationBackupManager,
    GenerationRecord,
)
from orchestrator.config import compute_freeze_manifest_sha256
from orchestrator.db import SwarmDB
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.main import cli_main
from orchestrator.models import AgentVerdict, RunRecord, RunState, TaskRecord
from orchestrator.sync_backup import LedgerSyncBackup

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


class _SimulatedCrash(RuntimeError):
    """Deterministic crash injected inside mocked RunStateMachine.execute_run."""


class _FakeRunStateMachine:
    """Lightweight RunStateMachine stand-in that exercises real DB, ledger, and scheduler checks."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        sync_backup: LedgerSyncBackup,
        on_execute: Callable[[str, SwarmDB, LedgerSyncBackup], None] | None = None,
        **_kwargs: Any,
    ) -> None:
        self.db = db
        self.sync_backup = sync_backup
        self.cloud_client = None
        self._on_execute = on_execute

    def execute_run(self, run_id: str) -> RunRecord:
        if self._on_execute is not None:
            self._on_execute(run_id, self.db, self.sync_backup)
        self.sync_backup.commit_state_transition(
            run_id,
            new_state=RunState.COMPLETED_AGENT_PHASE.value,
            agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
            audit_event={"event": "mock_run_completed", "run_id": run_id},
        )
        run = self.db.get_run(run_id)
        assert run is not None
        return run


class TestAdv9FreezeManifestInvariance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.freeze_yaml = self._write_freeze_config(self.base / "experiment_freeze.yaml")
        self.env_a = self._create_env(self.base / "env_a")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _write_freeze_config(path: Path) -> Path:
        cfg = {
            "freeze_version": "p1-adv9-test-v1",
            "execution_mode": "MODE_A_EVO",
            "arms_enabled": [
                "G1_SINGLE_NO_CLOUD",
                "G2_SINGLE_WITH_CLOUD",
            ],
            "budgets": {
                "max_wall_time_per_run_sec": 600,
                "max_retries_per_run": 2,
                "max_same_error_hash_repeats": 2,
                "parallel_slots_g3_g4": 2,
                "cloud_review_timeout_sec": 300,
                "container_memory_limit_gib": 6.0,
                "strata_host_ram_limit_gib": 30.0,
            },
            "cloud_review": {
                "require_exact_patch_sha256": True,
                "max_format_repair_requests": 2,
                "poll_interval_sec": 15,
            },
            "backup_policy": {
                "mode": "SYNC_ON_STATE_COMMIT",
            },
        }
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        return path

    def _create_env(self, root: Path) -> dict[str, Path]:
        root.mkdir(parents=True, exist_ok=True)
        db_path = root / "state" / "swarm.db"
        ledger_dir = root / "ledger_repo"
        snapshots_dir = root / "snapshots"
        snapshots_dir.mkdir(parents=True, exist_ok=True)
        specs_dir = root / "specs"
        specs_dir.mkdir(parents=True, exist_ok=True)
        profiles_dir = root / "gate1_profiles"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        prompts_dir = root / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        (prompts_dir / "system.txt").write_text("dummy prompt v1\n", encoding="utf-8")
        rubric_file = root / "rubric.yaml"
        rubric_file.write_text("version: rubric-test-v1\nmax_score: 3\n", encoding="utf-8")
        staging_dir = root / "backup_staging"
        unused_backup_target = root / "unused_backup_target"

        for task_id, body in (("EVAL-01", "spec-one-v1"), ("EVAL-02", "spec-two-v1")):
            (snapshots_dir / f"{task_id}.tar").write_bytes(f"dummy-tar-{task_id}\n".encode("utf-8"))
            (specs_dir / f"{task_id}.md").write_text(f"# {task_id}\n{body}\n", encoding="utf-8")
            (profiles_dir / f"{task_id}.yaml").write_text(
                yaml.safe_dump({"task_id": task_id, "steps": [{"name": "ok", "command": "true"}]}),
                encoding="utf-8",
            )

        node_paths_file = root / "node_paths.yaml"
        node_paths_file.write_text(
            yaml.safe_dump(
                {
                    "control_plane": {
                        "host": "k8-plus",
                        "base_dir": str(root),
                        "db_path": str(db_path),
                        "ledger_repo_dir": str(ledger_dir),
                        "hidden_assets_dir": str(root / "hidden_assets"),
                        "protected_paths_file": str(PROTECTED_FILE),
                        "gate1_profiles_dir": str(profiles_dir),
                        "prompts_dir": str(prompts_dir),
                        "rubric_file": str(rubric_file),
                        "readonly_source_repo": "",
                    },
                    "compute_plane_mode_a": {
                        "host": "evo-x3",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(root / "nuget"),
                        "snapshots_dir": str(snapshots_dir),
                        "workdirs_root": str(root / "workdirs"),
                        "strata_endpoint": "http://127.0.0.1:8080/v1/chat/completions",
                        "strata_model_id": "dummy-model",
                        "os_ram_limit_gib": 61.4,
                        "os_reserved_ram_gib": 21.4,
                        "safety_margin_gib": 4.0,
                    },
                    "compute_plane_mode_b": {
                        "host": "k8-plus",
                        "ssh_target": "",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(root / "nuget"),
                        "snapshots_dir": str(snapshots_dir),
                        "workdirs_root": str(root / "workdirs"),
                    },
                    "gateway_and_backup": {
                        "isolated_github_repo": "",
                        "backup_git_mirror_remote": "",
                        "backup_sqlite_rsync_target": str(unused_backup_target),
                        "backup_staging_dir": str(staging_dir),
                        "review_request_label": "swarm-review-requested",
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        # Initialize DB and Git ledger_repo via CLI init-db.
        init_buf = io.StringIO()
        with contextlib.redirect_stdout(init_buf):
            rc = cli_main(
                [
                    "--freeze-config",
                    str(self.freeze_yaml),
                    "--node-paths",
                    str(node_paths_file),
                    "init-db",
                ]
            )
        self.assertEqual(rc, 0)

        db = SwarmDB(db_path)
        try:
            for idx, task_id in enumerate(("EVAL-01", "EVAL-02"), start=1):
                db.upsert_task(
                    TaskRecord(
                        task_id=task_id,
                        split="evaluation",
                        snapshot_sha=f"{idx:040x}",
                        difficulty="M",
                        difficulty_weight=3,
                        spec_path=str(specs_dir / f"{task_id}.md"),
                        gate1_profile_path=str(profiles_dir / f"{task_id}.yaml"),
                        hidden_eval_dir=str(root / "hidden_assets" / task_id),
                    )
                )
        finally:
            db.close()

        return {
            "root": root,
            "db_path": db_path,
            "ledger_dir": ledger_dir,
            "node_paths_file": node_paths_file,
            "specs_dir": specs_dir,
            "prompts_dir": prompts_dir,
            "staging_dir": staging_dir,
            "unused_backup_target": unused_backup_target,
        }

    def _run_cli(
        self,
        env: dict[str, Path],
        sub_argv: list[str],
        *,
        on_execute: Callable[[str, SwarmDB, LedgerSyncBackup], None] | None = None,
    ) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()

        def _sm_factory(**kwargs: Any) -> _FakeRunStateMachine:
            return _FakeRunStateMachine(
                db=kwargs["db"],
                sync_backup=kwargs["sync_backup"],
                on_execute=on_execute,
            )

        argv = [
            "--freeze-config",
            str(self.freeze_yaml),
            "--node-paths",
            str(env["node_paths_file"]),
            *sub_argv,
        ]
        with (
            mock.patch("orchestrator.main.load_forbidden_leak_tokens", return_value=None),
            mock.patch(
                "orchestrator.main.create_execution_backend",
                return_value=LocalSubprocessBackend(),
            ),
            mock.patch("orchestrator.main.RunStateMachine", side_effect=_sm_factory),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = cli_main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _list_runs(self, db_path: Path) -> list[RunRecord]:
        db = SwarmDB(db_path)
        try:
            return db.list_runs()
        finally:
            db.close()

    def test_partial_task_id_and_full_run_record_identical_freeze_sha_and_print_before_start(
        self,
    ) -> None:
        """Completion criterion 1 & single-plan #3: partial vs full run record identical freeze_sha and print before start."""
        observed_before_execute: list[str] = []

        # Run partial subset (--task-id EVAL-01) and assert freeze_sha256 is already printed before execute_run.
        out_buf = io.StringIO()
        err_buf = io.StringIO()

        def _check_printed_before_exec(
            run_id: str, _db: SwarmDB, _sync: LedgerSyncBackup
        ) -> None:
            observed_before_execute.append(out_buf.getvalue())

        def _sm_factory(**kwargs: Any) -> _FakeRunStateMachine:
            return _FakeRunStateMachine(
                db=kwargs["db"],
                sync_backup=kwargs["sync_backup"],
                on_execute=_check_printed_before_exec,
            )

        with (
            mock.patch("orchestrator.main.load_forbidden_leak_tokens", return_value=None),
            mock.patch(
                "orchestrator.main.create_execution_backend",
                return_value=LocalSubprocessBackend(),
            ),
            mock.patch("orchestrator.main.RunStateMachine", side_effect=_sm_factory),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc_partial = cli_main(
                [
                    "--freeze-config",
                    str(self.freeze_yaml),
                    "--node-paths",
                    str(self.env_a["node_paths_file"]),
                    "run",
                    "--task-id",
                    "EVAL-01",
                ]
            )

        self.assertEqual(rc_partial, 0, err_buf.getvalue())
        self.assertGreaterEqual(len(observed_before_execute), 1)
        pre_start_line = observed_before_execute[0].splitlines()[0]
        pre_start_event = json.loads(pre_start_line)
        self.assertEqual(pre_start_event["event"], "run_start")
        sha_from_pre_start = pre_start_event["freeze_sha256"]
        self.assertEqual(len(sha_from_pre_start), 64)

        full_lines = out_buf.getvalue().splitlines()
        summary_partial = json.loads("\n".join(full_lines[1:]))
        self.assertEqual(summary_partial["freeze_sha256"], sha_from_pre_start)
        self.assertEqual(
            sorted(summary_partial["completed_runs"]),
            ["run-eval-01-g1", "run-eval-01-g2"],
        )

        # Only EVAL-01 should have been enqueued (--task-id controls enqueue scope only).
        runs_after_partial = self._list_runs(self.env_a["db_path"])
        self.assertEqual(sorted(r.task_id for r in runs_after_partial), ["EVAL-01", "EVAL-01"])
        partial_hashes = {r.experiment_freeze_sha256 for r in runs_after_partial}
        self.assertEqual(partial_hashes, {sha_from_pre_start})

        # Now invoke full run (--task-id EVAL-01 --task-id EVAL-02) on the same DB.
        rc_full, out_full, err_full = self._run_cli(
            self.env_a,
            ["run", "--task-id", "EVAL-01", "--task-id", "EVAL-02"],
        )
        self.assertEqual(rc_full, 0, err_full)
        full_start_event = json.loads(out_full.splitlines()[0])
        self.assertEqual(full_start_event["freeze_sha256"], sha_from_pre_start)

        runs_after_full = self._list_runs(self.env_a["db_path"])
        self.assertEqual(len(runs_after_full), 4)
        self.assertEqual(
            {r.experiment_freeze_sha256 for r in runs_after_full},
            {sha_from_pre_start},
        )

        # Also verify invoking `run` with no --task-id on the same DB produces the identical freeze_sha.
        rc_noargs, out_noargs, err_noargs = self._run_cli(self.env_a, ["run"])
        self.assertEqual(rc_noargs, 0, err_noargs)
        noargs_start_event = json.loads(out_noargs.splitlines()[0])
        self.assertEqual(noargs_start_event["freeze_sha256"], sha_from_pre_start)

    def test_partial_run_resumed_without_task_id_succeeds_and_input_change_triggers_freeze_mismatch(
        self,
    ) -> None:
        """Completion criterion 2 & single-plan #4: resume without --task-id succeeds; mutated freeze input fails with exit 22."""
        # 1. Start partial run (--task-id EVAL-01) and simulate crash while first run is in GENERATING.
        crashed_run_ids: list[str] = []

        def _crash_on_first_run(
            run_id: str, _db: SwarmDB, sync: LedgerSyncBackup
        ) -> None:
            sync.commit_state_transition(
                run_id,
                new_state=RunState.GENERATING.value,
                audit_event={"event": "enter_generating_before_crash", "run_id": run_id},
            )
            crashed_run_ids.append(run_id)
            raise _SimulatedCrash("simulated crash during GENERATING")

        with self.assertRaises(_SimulatedCrash):
            self._run_cli(
                self.env_a,
                ["run", "--task-id", "EVAL-01"],
                on_execute=_crash_on_first_run,
            )

        self.assertEqual(len(crashed_run_ids), 1)
        crashed_id = crashed_run_ids[0]
        runs_before_resume = {r.run_id: r for r in self._list_runs(self.env_a["db_path"])}
        self.assertEqual(runs_before_resume[crashed_id].state, RunState.GENERATING.value)
        recorded_sha = runs_before_resume[crashed_id].experiment_freeze_sha256

        # 2. Resume with NO --task-id -> MUST NOT raise FREEZE_MISMATCH and MUST complete queued/recovered runs.
        rc_resume, out_resume, err_resume = self._run_cli(self.env_a, ["run"])
        self.assertEqual(rc_resume, 0, err_resume)
        resume_start_event = json.loads(out_resume.splitlines()[0])
        self.assertEqual(resume_start_event["freeze_sha256"], recorded_sha)
        runs_after_resume = {r.run_id: r for r in self._list_runs(self.env_a["db_path"])}
        for rid in ("run-eval-01-g1", "run-eval-01-g2"):
            self.assertEqual(runs_after_resume[rid].state, RunState.COMPLETED_AGENT_PHASE.value)
            self.assertEqual(runs_after_resume[rid].experiment_freeze_sha256, recorded_sha)

        # 3. Start EVAL-02, simulate crash in GENERATING, mutate a frozen input (EVAL-01 spec), then resume -> MUST exit 22.
        crashed_eval2: list[str] = []

        def _crash_eval2(run_id: str, _db: SwarmDB, sync: LedgerSyncBackup) -> None:
            sync.commit_state_transition(
                run_id,
                new_state=RunState.GENERATING.value,
                audit_event={"event": "enter_generating_eval2", "run_id": run_id},
            )
            crashed_eval2.append(run_id)
            raise _SimulatedCrash("simulated crash on EVAL-02")

        with self.assertRaises(_SimulatedCrash):
            self._run_cli(
                self.env_a,
                ["run", "--task-id", "EVAL-02"],
                on_execute=_crash_eval2,
            )
        self.assertEqual(len(crashed_eval2), 1)
        eval2_crashed_id = crashed_eval2[0]

        # Mutate frozen input (spec file of another registered task, EVAL-01).
        (self.env_a["specs_dir"] / "EVAL-01.md").write_text(
            "# EVAL-01\nspec-one-v2-mutated\n", encoding="utf-8"
        )

        rc_mismatch, out_mismatch, err_mismatch = self._run_cli(self.env_a, ["run"])
        self.assertEqual(rc_mismatch, 22, f"expected exit 22, stderr={err_mismatch!r}")
        self.assertIn("FREEZE_MISMATCH_ERROR", err_mismatch)

        # Pre-start output should show the new (mismatched) freeze_sha256 before failing closed.
        mismatch_start_event = json.loads(out_mismatch.splitlines()[0])
        self.assertNotEqual(mismatch_start_event["freeze_sha256"], recorded_sha)

        # Crashed run state must remain unmutated (fail-closed before state mutation).
        runs_after_mismatch = {r.run_id: r for r in self._list_runs(self.env_a["db_path"])}
        self.assertEqual(runs_after_mismatch[eval2_crashed_id].state, RunState.GENERATING.value)

    def test_cli_backup_records_same_freeze_sha_as_run_without_real_transfer(self) -> None:
        """Completion criterion 3 & single-plan #2: backup records the exact same freeze_sha as run without real transfer."""
        rc_run, out_run, err_run = self._run_cli(
            self.env_a,
            ["run", "--task-id", "EVAL-01"],
        )
        self.assertEqual(rc_run, 0, err_run)
        run_freeze_sha = json.loads(out_run.splitlines()[0])["freeze_sha256"]
        runs = self._list_runs(self.env_a["db_path"])
        self.assertEqual({r.experiment_freeze_sha256 for r in runs}, {run_freeze_sha})

        staged_records: list[GenerationRecord] = []

        def _mock_transfer_and_confirm(
            _mgr: GenerationBackupManager,
            gen: GenerationRecord,
            **_kwargs: Any,
        ) -> BackupResult:
            staged_records.append(gen)
            return BackupResult(
                status=BackupStatusCode.CONFIRMED.value,
                confirmed=True,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail="mocked transfer (no real transfer performed)",
            )

        backup_out = io.StringIO()
        backup_err = io.StringIO()
        with (
            mock.patch.object(
                GenerationBackupManager,
                "transfer_and_confirm",
                autospec=True,
                side_effect=_mock_transfer_and_confirm,
            ),
            contextlib.redirect_stdout(backup_out),
            contextlib.redirect_stderr(backup_err),
        ):
            rc_backup = cli_main(
                [
                    "--freeze-config",
                    str(self.freeze_yaml),
                    "--node-paths",
                    str(self.env_a["node_paths_file"]),
                    "backup",
                ]
            )

        self.assertEqual(rc_backup, 0, backup_err.getvalue())
        self.assertEqual(len(staged_records), 1)
        # Real transfer destination was never written to.
        self.assertFalse(self.env_a["unused_backup_target"].exists())

        backup_payload = json.loads(backup_out.getvalue())
        self.assertEqual(backup_payload["result"]["freeze_manifest_sha256"], run_freeze_sha)

        # Verify staged bundle_manifest.json and freeze_manifest.json directly.
        staged_dir = Path(staged_records[0].local_bundle_dir)
        bundle_manifest = json.loads(
            (staged_dir / "bundle_manifest.json").read_text(encoding="utf-8")
        )
        freeze_manifest_doc = json.loads(
            (staged_dir / "freeze_manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(bundle_manifest["freeze_manifest_sha256"], run_freeze_sha)
        self.assertEqual(compute_freeze_manifest_sha256(freeze_manifest_doc), run_freeze_sha)
        self.assertEqual(
            sorted(entry["label"] for entry in freeze_manifest_doc["specs"]),
            ["EVAL-01", "EVAL-02"],
        )
        self.assertEqual(len(freeze_manifest_doc["planned_runs"]), 4)


if __name__ == "__main__":
    unittest.main()
