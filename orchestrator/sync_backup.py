"""Git-first ledger commits, SQLite synchronized backups, and Fail-Closed integrity checks.

Reference: DESIGN.md Section 1 & 6.3, DEPLOYMENT.md Section 3, ACCEPTANCE_TESTS.md AT-14.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator.config import assert_not_production_repo
from orchestrator.db import SwarmDB


class LedgerIntegrityError(RuntimeError):
    """Fail-Closed error raised when SQLite ledger_git_sha does not exist in Git ledger_repo."""


class LedgerSyncBackup:
    """Manages Git-first commit -> SQLite commit -> mirror/snapshot backup."""

    def __init__(
        self,
        ledger_repo_dir: Path,
        db: SwarmDB,
        *,
        mirror_git_remote: str | None = None,
        sqlite_backup_dir: Path | None = None,
    ) -> None:
        assert_not_production_repo(mirror_git_remote)
        self.ledger_repo_dir = Path(ledger_repo_dir)
        self.db = db
        self.mirror_git_remote = mirror_git_remote
        self.sqlite_backup_dir = Path(sqlite_backup_dir) if sqlite_backup_dir else None

    def ensure_ledger_repo(self) -> None:
        self.ledger_repo_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("claims", "patches", "audit", "audit/acceptance", "reviews"):
            (self.ledger_repo_dir / sub).mkdir(parents=True, exist_ok=True)
        if not (self.ledger_repo_dir / ".git").exists():
            self._git("init")
            self._git("config", "user.name", "swarm-phase1-orchestrator")
            self._git("config", "user.email", "swarm-phase1@localhost")
            keep = self.ledger_repo_dir / ".gitkeep"
            keep.write_text("swarm-phase1 ledger_repo\n", encoding="utf-8")
            self._git("add", ".gitkeep")
            self._git("commit", "-m", "chore: initialize ledger_repo")

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.ledger_repo_dir), *args],
            capture_output=True,
            text=True,
            check=check,
        )

    def head_sha(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def commit_exists(self, sha: str) -> bool:
        if not sha:
            return False
        res = self._git("cat-file", "-t", sha, check=False)
        return res.returncode == 0 and res.stdout.strip() == "commit"

    def append_audit_event(self, run_id: str, event: dict[str, Any]) -> Path:
        self.ensure_ledger_repo()
        audit_file = self.ledger_repo_dir / "audit" / f"{run_id}.jsonl"
        payload = dict(event)
        payload.setdefault(
            "timestamp", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        )
        with audit_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        return audit_file

    def write_claim_json(self, run_id: str, claim_data: dict[str, Any]) -> Path:
        self.ensure_ledger_repo()
        claim_file = self.ledger_repo_dir / "claims" / f"{run_id}.json"
        claim_file.write_text(
            json.dumps(claim_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return claim_file

    def commit_ledger(self, message: str, paths: list[Path] | None = None) -> str:
        """Phase 1 of 2-phase commit: commit ledger_repo artifacts and return commit SHA H."""
        self.ensure_ledger_repo()
        if paths:
            rel_paths = [str(Path(p).resolve().relative_to(self.ledger_repo_dir.resolve())) for p in paths]
            self._git("add", *rel_paths)
        else:
            self._git("add", "-A")
        status = self._git("status", "--porcelain").stdout.strip()
        if status:
            self._git("commit", "-m", message)
        return self.head_sha()

    def commit_state_transition(
        self,
        run_id: str,
        *,
        new_state: str,
        audit_event: dict[str, Any],
        extra_paths: list[Path] | None = None,
        sync_backup: bool = True,
        **run_updates: Any,
    ) -> str:
        """Execute 2-phase commit: Git commit (H) -> SQLite commit(ledger_git_sha=H) -> backup."""
        audit_file = self.append_audit_event(run_id, audit_event)
        paths_to_add = [audit_file]
        if extra_paths:
            paths_to_add.extend(extra_paths)
        git_sha = self.commit_ledger(
            f"state({run_id}): transition to {new_state}", paths=paths_to_add
        )
        self.db.update_run_state(
            run_id, state=new_state, ledger_git_sha=git_sha, **run_updates
        )
        if sync_backup:
            self.sync_backups(git_sha)
        return git_sha

    def sync_backups(self, git_sha: str) -> Path | None:
        """Phase 3: Push Git mirror (if configured), then create SQLite snapshot <ts>_<H>.db."""
        if self.mirror_git_remote:
            assert_not_production_repo(self.mirror_git_remote)
            self._git("push", "--mirror", self.mirror_git_remote)
        if self.sqlite_backup_dir:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap_name = f"{ts}_{git_sha[:12]}.db"
            snap_path = self.sqlite_backup_dir / snap_name
            return self.db.backup_to(snap_path)
        return None

    def verify_integrity_fail_closed(self) -> list[str]:
        """Verify every run's ledger_git_sha exists in Git ledger_repo.

        Per DEPLOYMENT.md 3.2 & AT-14: if SQLite references a ledger_git_sha not
        present in Git, raise LedgerIntegrityError immediately (Fail-Closed).
        """
        self.ensure_ledger_repo()
        checked: list[str] = []
        for run in self.db.list_runs():
            if run.ledger_git_sha:
                if not self.commit_exists(run.ledger_git_sha):
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Run {run.run_id!r} references ledger_git_sha "
                        f"{run.ledger_git_sha!r} which does not exist in {self.ledger_repo_dir}"
                    )
                checked.append(run.ledger_git_sha)
        return checked

    @staticmethod
    def restore_from_backup(
        mirror_git_repo: Path,
        sqlite_snapshot_path: Path,
        restore_ledger_dir: Path,
        restore_db_path: Path,
    ) -> tuple[SwarmDB, LedgerSyncBackup]:
        """Restore ledger_repo and SQLite snapshot into a fresh directory and verify integrity."""
        if restore_ledger_dir.exists():
            shutil.rmtree(restore_ledger_dir)
        subprocess.run(
            ["git", "clone", str(mirror_git_repo), str(restore_ledger_dir)],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(restore_ledger_dir), "config", "user.name", "swarm-phase1-orchestrator"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(restore_ledger_dir), "config", "user.email", "swarm-phase1@localhost"],
            capture_output=True,
            text=True,
            check=True,
        )
        restore_db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sqlite_snapshot_path, restore_db_path)
        db = SwarmDB(restore_db_path)
        sync = LedgerSyncBackup(restore_ledger_dir, db)
        sync.verify_integrity_fail_closed()
        return db, sync
