"""Step 1 tests: SQLite schema invariants, WAL/FULL pragmas, backup restore, Fail-Closed."""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.config import (
    ProductionInterferenceError,
    assert_not_production_repo,
    compute_experiment_freeze_sha256,
    load_experiment_freeze,
    load_node_paths,
)
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.models import RunRecord, TaskRecord
from orchestrator.sync_backup import LedgerIntegrityError, LedgerSyncBackup

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestStep1PersistenceAndBackup(unittest.TestCase):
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

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_pragmas_wal_full_fk(self) -> None:
        pragmas = self.db.get_pragmas()
        self.assertEqual(str(pragmas["journal_mode"]).lower(), "wal")
        self.assertEqual(int(pragmas["synchronous"]), 2)  # FULL == 2
        self.assertEqual(int(pragmas["foreign_keys"]), 1)

    def test_claimed_refuted_requires_non_empty_evidence_ref(self) -> None:
        # NULL evidence must fail CHECK constraint
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.create_run(
                RunRecord(
                    run_id="run-refute-null",
                    experiment_freeze_sha256="0" * 64,
                    task_id="CAL-01",
                    arm="G1_SINGLE_NO_CLOUD",
                    state="COMPLETED_AGENT_PHASE",
                    agent_verdict="CLAIMED_REFUTED",
                    agent_evidence_ref=None,
                )
            )

        # Empty string evidence must fail
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.create_run(
                RunRecord(
                    run_id="run-refute-empty",
                    experiment_freeze_sha256="0" * 64,
                    task_id="CAL-01",
                    arm="G1_SINGLE_NO_CLOUD",
                    state="COMPLETED_AGENT_PHASE",
                    agent_verdict="CLAIMED_REFUTED",
                    agent_evidence_ref="   ",
                )
            )

        # Valid evidence ref succeeds
        self.db.create_run(
            RunRecord(
                run_id="run-refute-ok",
                experiment_freeze_sha256="0" * 64,
                task_id="CAL-01",
                arm="G1_SINGLE_NO_CLOUD",
                state="COMPLETED_AGENT_PHASE",
                agent_verdict="CLAIMED_REFUTED",
                agent_evidence_ref="audit/refutation-proof.md",
            )
        )
        fetched = self.db.get_run("run-refute-ok")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.agent_verdict, "CLAIMED_REFUTED")

    def test_two_phase_sync_backup_restore_and_fail_closed(self) -> None:
        # Set up bare mirror repo (simulating Mac mini M4 backup)
        mirror_bare = self.base / "mac_mini_backup" / "ledger_repo.git"
        mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(mirror_bare)],
            check=True,
            capture_output=True,
        )
        sqlite_snaps = self.base / "mac_mini_backup" / "sqlite_snapshots"

        sync = LedgerSyncBackup(
            self.ledger_dir,
            self.db,
            mirror_git_remote=str(mirror_bare),
            sqlite_backup_dir=sqlite_snaps,
        )
        self.db.create_run(
            RunRecord(
                run_id="run-001",
                experiment_freeze_sha256="1" * 64,
                task_id="CAL-01",
                arm="G4_MULTI_WITH_CLOUD",
                state="QUEUED",
                started_at=utc_now_iso(),
            )
        )
        git_sha = sync.commit_state_transition(
            "run-001",
            new_state="GENERATING",
            audit_event={"event": "enter_generating", "run_id": "run-001"},
        )
        self.assertTrue(sync.commit_exists(git_sha))
        snaps = list(sqlite_snaps.glob("*.db"))
        self.assertEqual(len(snaps), 1)

        # AT-14 (1): Restore into a fresh directory and continue safely
        restored_db, restored_sync = LedgerSyncBackup.restore_from_backup(
            mirror_bare,
            snaps[0],
            self.base / "restored" / "ledger_repo",
            self.base / "restored" / "swarm.db",
        )
        try:
            restored_run = restored_db.get_run("run-001")
            self.assertIsNotNone(restored_run)
            self.assertEqual(restored_run.ledger_git_sha, git_sha)
            self.assertEqual(restored_run.state, "GENERATING")

            # AT-14 (2): Tamper ledger_git_sha to nonexistent commit -> MUST Fail-Closed
            restored_db.update_run_state(
                "run-001", state="GENERATING", ledger_git_sha="deadbeef" * 5
            )
            with self.assertRaises(LedgerIntegrityError):
                restored_sync.verify_integrity_fail_closed()
        finally:
            restored_db.close()

    def test_config_loaders_and_production_guard(self) -> None:
        freeze = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
        self.assertEqual(freeze.freeze_version, "p1-eval-v1")
        self.assertEqual(len(freeze.arms_enabled), 4)
        node_paths = load_node_paths(REPO_ROOT / "config" / "node_paths.yaml")
        self.assertIn("control_plane", node_paths)
        sha = compute_experiment_freeze_sha256(
            REPO_ROOT / "config" / "experiment_freeze.yaml",
            REPO_ROOT / "config" / "protected_paths.txt",
        )
        self.assertEqual(len(sha), 64)
        with self.assertRaises(ProductionInterferenceError):
            assert_not_production_repo("https://github.com/uobnnisiuk/footprint-sim.git")


if __name__ == "__main__":
    unittest.main()
