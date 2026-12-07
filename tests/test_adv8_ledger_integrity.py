"""SWARM-ADV-8 tests: Fail-Closed ledger ancestry check, mirror push guard, and bundle ancestry verification."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.backup_bundle import GenerationBackupManager
from orchestrator.config import build_freeze_manifest
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.main import cli_main
from orchestrator.models import RunRecord, TaskRecord
from orchestrator.sync_backup import (
    LedgerIntegrityError,
    LedgerSyncBackup,
    check_mirror_refs_fast_forward,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FREEZE_YAML = REPO_ROOT / "config" / "experiment_freeze.yaml"
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _list_refs(repo_dir: Path) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "for-each-ref", "--format=%(refname) %(objectname)"],
        check=True,
        capture_output=True,
        text=True,
    )
    return sorted(line.strip() for line in res.stdout.splitlines() if line.strip())


class TestAdv8LedgerIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "state" / "swarm.db"
        self.ledger_dir = self.base / "ledger_repo"
        self.db = SwarmDB(self.db_path)
        self.db.initialize()
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path="specs/CAL-01.md",
                gate1_profile_path="config/gate1_profiles/CAL-01.yaml",
                hidden_eval_dir="hidden_assets/calibration/CAL-01",
            )
        )
        self.freeze_manifest = build_freeze_manifest(FREEZE_YAML, PROTECTED_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _create_run(self, run_id: str) -> None:
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="1" * 64,
                task_id="CAL-01",
                arm="G4_MULTI_WITH_CLOUD",
                state="QUEUED",
                started_at=utc_now_iso(),
            )
        )

    def _run_three_transitions(
        self, sync: LedgerSyncBackup, run_id: str, *, sync_backup: bool = False
    ) -> list[str]:
        shas: list[str] = []
        for idx, state in enumerate(("GENERATING", "GATE1_VERIFYING", "GATE2_REVIEWING"), start=1):
            sha = sync.commit_state_transition(
                run_id,
                new_state=state,
                audit_event={"event": f"step_{idx}", "run_id": run_id, "state": state},
                sync_backup=sync_backup,
            )
            shas.append(sha)
        return shas

    def _init_bare_mirror(self, name: str = "ledger_repo.git") -> Path:
        mirror_bare = self.base / "mirror_backup" / name
        mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(mirror_bare)],
            check=True,
            capture_output=True,
        )
        return mirror_bare

    def _write_node_paths(
        self,
        *,
        ledger_dir: Path,
        backup_target: str,
        mirror_remote: str = "",
    ) -> Path:
        cfg_path = self.base / "node_paths.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "control_plane": {
                        "base_dir": str(self.base),
                        "db_path": str(self.db_path),
                        "ledger_repo_dir": str(ledger_dir),
                        "hidden_assets_dir": str(self.base / "hidden_assets"),
                        "protected_paths_file": str(PROTECTED_FILE),
                        "gate1_profiles_dir": str(REPO_ROOT / "config" / "gate1_profiles"),
                        "readonly_source_repo": "",
                    },
                    "compute_plane_mode_a": {
                        "host": "evo-x3",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(self.base / "nuget"),
                        "snapshots_dir": str(self.base / "snapshots"),
                        "workdirs_root": str(self.base / "workdirs"),
                        "strata_endpoint": "http://localhost:8080/v1/chat/completions",
                    },
                    "compute_plane_mode_b": {
                        "host": "k8-plus",
                        "ssh_target": "",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(self.base / "nuget"),
                        "snapshots_dir": str(self.base / "snapshots"),
                        "workdirs_root": str(self.base / "workdirs"),
                    },
                    "gateway_and_backup": {
                        "isolated_github_repo": "",
                        "backup_git_mirror_remote": mirror_remote,
                        "backup_sqlite_rsync_target": backup_target,
                        "backup_staging_dir": str(self.base / "backup_staging"),
                        "review_request_label": "swarm-review-requested",
                    },
                }
            ),
            encoding="utf-8",
        )
        return cfg_path

    def test_rewound_ledger_head_fails_closed(self) -> None:
        sync = LedgerSyncBackup(self.ledger_dir, self.db)
        sync.ensure_ledger_repo()
        self._create_run("run-adv8-rewind")
        shas = self._run_three_transitions(sync, "run-adv8-rewind", sync_backup=False)
        latest_sha = shas[-1]

        subprocess.run(
            ["git", "-C", str(self.ledger_dir), "reset", "--hard", "HEAD~2"],
            check=True,
            capture_output=True,
        )

        # Commit object still exists in local object store, but is no longer an ancestor of HEAD.
        self.assertTrue(sync.commit_exists(latest_sha))
        self.assertFalse(sync.is_ancestor_of_head(latest_sha))
        with self.assertRaises(LedgerIntegrityError) as ctx:
            sync.verify_integrity_fail_closed()
        self.assertIn("not an ancestor of ledger HEAD", str(ctx.exception))

    def test_missing_ledger_repo_fails_closed_without_implicit_init(self) -> None:
        empty_ledger = self.base / "empty_ledger"
        empty_ledger.mkdir(parents=True, exist_ok=True)
        sync = LedgerSyncBackup(empty_ledger, self.db)

        with self.assertRaises(LedgerIntegrityError):
            sync.verify_integrity_fail_closed()
        self.assertFalse((empty_ledger / ".git").exists())

        # CLI `backup` must Fail-Closed (exit 20) and must not implicitly initialize ledger_repo.
        np_path = self._write_node_paths(
            ledger_dir=empty_ledger,
            backup_target=str(self.base / "backup_target"),
        )
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc = cli_main(
                [
                    "--freeze-config",
                    str(FREEZE_YAML),
                    "--node-paths",
                    str(np_path),
                    "backup",
                ]
            )
        self.assertEqual(rc, 20)
        self.assertFalse((empty_ledger / ".git").exists())

        # CLI `backup --status-only` is read-only and must succeed without creating `.git`.
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc_status = cli_main(
                [
                    "--freeze-config",
                    str(FREEZE_YAML),
                    "--node-paths",
                    str(np_path),
                    "backup",
                    "--status-only",
                ]
            )
        self.assertEqual(rc_status, 0)
        self.assertFalse((empty_ledger / ".git").exists())

    def test_mirror_push_guard_blocks_rewound_ledger_and_empty_dir(self) -> None:
        mirror_bare = self._init_bare_mirror()
        sync = LedgerSyncBackup(
            self.ledger_dir,
            self.db,
            mirror_git_remote=str(mirror_bare),
        )
        sync.ensure_ledger_repo()
        self._create_run("run-adv8-mirror")
        self._run_three_transitions(sync, "run-adv8-mirror", sync_backup=True)

        refs_before = _list_refs(mirror_bare)
        self.assertTrue(refs_before)

        # Case 1: rewound ledger_repo must be blocked by both sync_backups and _push_git_mirror.
        subprocess.run(
            ["git", "-C", str(self.ledger_dir), "reset", "--hard", "HEAD~2"],
            check=True,
            capture_output=True,
        )
        with self.assertRaises(LedgerIntegrityError):
            sync.sync_backups(sync.head_sha())
        self.assertEqual(_list_refs(mirror_bare), refs_before)

        mgr = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=self.ledger_dir,
            staging_dir=self.base / "staging_rewound",
            backup_target=str(self.base / "target_rewound"),
            mirror_git_remote=str(mirror_bare),
        )
        ok_push, reason_push = mgr._push_git_mirror()
        self.assertFalse(ok_push)
        self.assertTrue(reason_push)
        self.assertEqual(_list_refs(mirror_bare), refs_before)

        # Ensure temporary check namespace is never left behind in local repo.
        local_refs = _list_refs(self.ledger_dir)
        self.assertFalse(any(r.startswith("refs/swarm-mirror-check/") for r in local_refs))

        # Case 2: empty ledger_repo_dir must be blocked without mutating mirror refs or creating .git.
        empty_ledger = self.base / "empty_ledger_for_mirror"
        empty_ledger.mkdir(parents=True, exist_ok=True)
        sync_empty = LedgerSyncBackup(
            empty_ledger,
            self.db,
            mirror_git_remote=str(mirror_bare),
        )
        with self.assertRaises(LedgerIntegrityError):
            sync_empty.sync_backups("0" * 40)
        self.assertEqual(_list_refs(mirror_bare), refs_before)
        self.assertFalse((empty_ledger / ".git").exists())

        mgr_empty = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=empty_ledger,
            staging_dir=self.base / "staging_empty",
            backup_target=str(self.base / "target_empty"),
            mirror_git_remote=str(mirror_bare),
        )
        ok_empty, reason_empty = mgr_empty._push_git_mirror()
        self.assertFalse(ok_empty)
        self.assertTrue(reason_empty)
        self.assertEqual(_list_refs(mirror_bare), refs_before)
        self.assertFalse((empty_ledger / ".git").exists())

    def test_bundle_verification_rejects_rewound_ledger_and_accepts_healthy_bundle(self) -> None:
        sync = LedgerSyncBackup(self.ledger_dir, self.db)
        sync.ensure_ledger_repo()
        self._create_run("run-adv8-bundle")
        shas = self._run_three_transitions(sync, "run-adv8-bundle", sync_backup=False)
        latest_sha = shas[-1]

        mgr = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=self.ledger_dir,
            staging_dir=self.base / "backup_staging",
            backup_target=str(self.base / "backup_target"),
        )

        # Healthy bundle must pass verification and record ledger_ancestor_shas.
        healthy = mgr.stage_generation_bundle(
            freeze_manifest=self.freeze_manifest,
            generation_id="gen-healthy",
        )
        healthy_dir = Path(healthy.local_bundle_dir)
        ok_healthy, msg_healthy, manifest_healthy = GenerationBackupManager.verify_bundle_directory(
            healthy_dir
        )
        self.assertTrue(ok_healthy, msg_healthy)
        self.assertIsNotNone(manifest_healthy)
        git_head_doc = json.loads((healthy_dir / "git_head.json").read_text(encoding="utf-8"))
        self.assertIn("ledger_ancestor_shas", git_head_doc)
        self.assertIn(latest_sha, git_head_doc["ledger_ancestor_shas"])

        # Rewound bundle must fail verification because swarm.db references a non-ancestor SHA.
        subprocess.run(
            ["git", "-C", str(self.ledger_dir), "reset", "--hard", "HEAD~2"],
            check=True,
            capture_output=True,
        )
        rewound = mgr.stage_generation_bundle(
            freeze_manifest=self.freeze_manifest,
            generation_id="gen-rewound",
        )
        ok_rewound, msg_rewound, manifest_rewound = GenerationBackupManager.verify_bundle_directory(
            Path(rewound.local_bundle_dir)
        )
        self.assertFalse(ok_rewound)
        self.assertIsNone(manifest_rewound)
        self.assertIn("ledger_ancestor_shas", msg_rewound)

    def test_normal_transitions_push_mirror_successfully(self) -> None:
        mirror_bare = self._init_bare_mirror("normal_mirror.git")
        sqlite_snaps = self.base / "sqlite_snapshots"
        sync = LedgerSyncBackup(
            self.ledger_dir,
            self.db,
            mirror_git_remote=str(mirror_bare),
            sqlite_backup_dir=sqlite_snaps,
        )
        sync.ensure_ledger_repo()
        self._create_run("run-adv8-normal")

        shas = self._run_three_transitions(sync, "run-adv8-normal", sync_backup=True)
        latest_sha = shas[-1]

        self.assertEqual(sync.verify_integrity_fail_closed(), [latest_sha])
        ok_ff, msg_ff = check_mirror_refs_fast_forward(self.ledger_dir, str(mirror_bare))
        self.assertTrue(ok_ff, msg_ff)

        mirror_refs = _list_refs(mirror_bare)
        self.assertTrue(any(ref.endswith(f" {latest_sha}") for ref in mirror_refs))
        self.assertEqual(len(list(sqlite_snaps.glob("*.db"))), 3)

    def test_cli_evaluate_rewound_ledger_fails_closed_without_mutation(self) -> None:
        mirror_bare = self._init_bare_mirror("eval_rewind_mirror.git")
        sync = LedgerSyncBackup(
            self.ledger_dir,
            self.db,
            mirror_git_remote=str(mirror_bare),
        )
        sync.ensure_ledger_repo()
        run_id = "run-adv8-eval-rewind"
        self._create_run(run_id)
        shas = self._run_three_transitions(sync, run_id, sync_backup=True)
        mirror_refs_before = _list_refs(mirror_bare)
        self.assertTrue(mirror_refs_before)

        subprocess.run(
            ["git", "-C", str(self.ledger_dir), "reset", "--hard", "HEAD~2"],
            check=True,
            capture_output=True,
        )

        head_before = sync.head_sha()
        run_before = self.db.get_run(run_id)
        self.assertIsNotNone(run_before)
        assert run_before is not None
        self.assertEqual(run_before.ledger_git_sha, shas[-1])
        self.assertNotEqual(head_before, run_before.ledger_git_sha)

        for label, mirror_remote in (
            ("without_mirror", ""),
            ("with_mirror", str(mirror_bare)),
        ):
            with self.subTest(config=label):
                np_path = self._write_node_paths(
                    ledger_dir=self.ledger_dir,
                    backup_target=str(self.base / f"backup_target_eval_rewind_{label}"),
                    mirror_remote=mirror_remote,
                )
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = cli_main(
                        [
                            "--freeze-config",
                            str(FREEZE_YAML),
                            "--node-paths",
                            str(np_path),
                            "evaluate",
                        ]
                    )
                self.assertEqual(rc, 20, err_buf.getvalue())
                self.assertEqual(sync.head_sha(), head_before)
                run_after = self.db.get_run(run_id)
                self.assertIsNotNone(run_after)
                assert run_after is not None
                self.assertEqual(run_after.state, run_before.state)
                self.assertEqual(run_after.ledger_git_sha, run_before.ledger_git_sha)
                if mirror_remote:
                    self.assertEqual(_list_refs(mirror_bare), mirror_refs_before)

    def test_cli_evaluate_empty_ledger_dir_fails_closed_without_implicit_init(self) -> None:
        mirror_bare = self._init_bare_mirror("eval_empty_mirror.git")
        mirror_refs_before = _list_refs(mirror_bare)

        for label, mirror_remote in (
            ("without_mirror", ""),
            ("with_mirror", str(mirror_bare)),
        ):
            with self.subTest(config=label):
                empty_ledger = self.base / f"empty_ledger_eval_{label}"
                empty_ledger.mkdir(parents=True, exist_ok=True)
                np_path = self._write_node_paths(
                    ledger_dir=empty_ledger,
                    backup_target=str(self.base / f"backup_target_eval_empty_{label}"),
                    mirror_remote=mirror_remote,
                )
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = cli_main(
                        [
                            "--freeze-config",
                            str(FREEZE_YAML),
                            "--node-paths",
                            str(np_path),
                            "evaluate",
                        ]
                    )
                self.assertEqual(rc, 20, err_buf.getvalue())
                self.assertFalse((empty_ledger / ".git").exists())
                if mirror_remote:
                    self.assertEqual(_list_refs(mirror_bare), mirror_refs_before)


if __name__ == "__main__":
    unittest.main()
