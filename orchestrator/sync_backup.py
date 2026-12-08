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


_MIRROR_CHECK_REF_PREFIX = "refs/swarm-mirror-check/"


def check_mirror_refs_fast_forward(ledger_repo_dir: Path, remote: str) -> tuple[bool, str]:
    """Verify every existing ref on the mirror remote exists locally and is an ancestor of the local ref.

    Returns (True, reason) for an empty mirror or when all mirror refs are fast-forwardable.
    Returns (False, reason) when the remote is empty/unreachable, the local ledger repo is missing,
    any mirror ref would be deleted locally, or any mirror ref is not an ancestor of its local ref.
    """
    ledger_dir = Path(ledger_repo_dir)
    remote_str = (remote or "").strip()
    if not remote_str:
        return False, "mirror_git_remote is empty"
    assert_not_production_repo(remote_str)
    if not (ledger_dir / ".git").exists():
        return False, f"Git ledger_repo does not exist at {ledger_dir}"

    ls_res = subprocess.run(
        ["git", "-C", str(ledger_dir), "ls-remote", remote_str],
        capture_output=True,
        text=True,
        check=False,
    )
    if ls_res.returncode != 0:
        detail = ls_res.stderr.strip() or ls_res.stdout.strip() or f"git ls-remote exit {ls_res.returncode}"
        return False, f"failed to inspect mirror remote {remote_str!r}: {detail}"

    remote_refs: list[tuple[str, str]] = []
    for raw_line in ls_res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        sha, refname = parts[0].strip(), parts[1].strip()
        if not refname.startswith("refs/"):
            continue
        if refname.endswith("^{}"):
            continue
        if refname.startswith(_MIRROR_CHECK_REF_PREFIX):
            continue
        remote_refs.append((refname, sha))

    if not remote_refs:
        return True, "empty mirror"

    local_res = subprocess.run(
        ["git", "-C", str(ledger_dir), "for-each-ref", "--format=%(refname) %(objectname)"],
        capture_output=True,
        text=True,
        check=False,
    )
    if local_res.returncode != 0:
        detail = local_res.stderr.strip() or local_res.stdout.strip() or f"git for-each-ref exit {local_res.returncode}"
        return False, f"failed to list local refs in {ledger_dir}: {detail}"

    local_refs: dict[str, str] = {}
    for raw_line in local_res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        refname, sha = parts[0].strip(), parts[1].strip()
        if refname.startswith(_MIRROR_CHECK_REF_PREFIX):
            continue
        local_refs[refname] = sha

    missing_local = sorted(refname for refname, _ in remote_refs if refname not in local_refs)
    if missing_local:
        return (
            False,
            f"mirror ref(s) missing locally (would be deleted by --mirror): {', '.join(missing_local)}",
        )

    needs_fetch = False
    for _, remote_sha in remote_refs:
        chk = subprocess.run(
            ["git", "-C", str(ledger_dir), "cat-file", "-e", remote_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if chk.returncode != 0:
            needs_fetch = True
            break

    fetched_temp = False
    try:
        if needs_fetch:
            fetched_temp = True
            fetch_res = subprocess.run(
                [
                    "git",
                    "-C",
                    str(ledger_dir),
                    "fetch",
                    "--no-tags",
                    remote_str,
                    f"+refs/*:{_MIRROR_CHECK_REF_PREFIX}*",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if fetch_res.returncode != 0:
                detail = (
                    fetch_res.stderr.strip()
                    or fetch_res.stdout.strip()
                    or f"git fetch exit {fetch_res.returncode}"
                )
                return False, f"failed to fetch mirror objects from {remote_str!r}: {detail}"

        for refname, remote_sha in remote_refs:
            local_sha = local_refs[refname]
            if remote_sha == local_sha:
                continue
            mb_res = subprocess.run(
                ["git", "-C", str(ledger_dir), "merge-base", "--is-ancestor", remote_sha, local_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            if mb_res.returncode != 0:
                return (
                    False,
                    f"mirror ref {refname!r} ({remote_sha}) is not an ancestor of local ref {refname!r} ({local_sha})",
                )
        return True, "mirror refs are fast-forward"
    finally:
        if fetched_temp:
            tmp_refs_res = subprocess.run(
                [
                    "git",
                    "-C",
                    str(ledger_dir),
                    "for-each-ref",
                    "--format=%(refname)",
                    _MIRROR_CHECK_REF_PREFIX.rstrip("/"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if tmp_refs_res.returncode == 0:
                for tmp_ref in tmp_refs_res.stdout.splitlines():
                    tmp_ref = tmp_ref.strip()
                    if tmp_ref:
                        subprocess.run(
                            ["git", "-C", str(ledger_dir), "update-ref", "-d", tmp_ref],
                            capture_output=True,
                            text=True,
                            check=False,
                        )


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

    def is_ancestor_of_head(self, sha: str) -> bool:
        if not sha:
            return False
        if not (self.ledger_repo_dir / ".git").exists():
            return False
        res = self._git("merge-base", "--is-ancestor", sha, "HEAD", check=False)
        return res.returncode == 0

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

    def _list_tracked_files(self) -> set[str]:
        """Return the set of Git-tracked POSIX paths in ledger_repo (Fail-Closed on git error)."""
        ls_res = self._git("ls-files", "-z", check=False)
        if ls_res.returncode != 0:
            detail = (
                ls_res.stderr.strip()
                or ls_res.stdout.strip()
                or f"git ls-files exit {ls_res.returncode}"
            )
            raise LedgerIntegrityError(
                f"FAIL-CLOSED: failed to list tracked files in {self.ledger_repo_dir}: {detail}"
            )
        return {entry for entry in ls_res.stdout.split("\0") if entry}

    def _collect_existing_evidence_files(
        self,
    ) -> list[tuple[str, str, str, str, Path]]:
        """Validate and collect all DB-referenced evidence files (existence & ledger containment).

        Returns a list of (run_id, candidate_id, field_name, normalized_rel_posix, abs_path).
        Raises LedgerIntegrityError (Fail-Closed) if any referenced file is missing or invalid.
        """
        ledger_root = self.ledger_repo_dir.resolve()
        entries: list[tuple[str, str, str, str, Path]] = []

        def _validate_ref(
            run_id: str, candidate_id: str, field_name: str, rel_path_raw: str
        ) -> None:
            rel_str = (rel_path_raw or "").strip()
            if not rel_str:
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Run {run_id!r}, candidate {candidate_id!r} has empty "
                    f"{field_name} reference"
                )
            rel_obj = Path(rel_str)
            if rel_obj.is_absolute():
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Run {run_id!r}, candidate {candidate_id!r} {field_name} "
                    f"{rel_path_raw!r} must be a ledger-relative path"
                )
            target = self.ledger_repo_dir / rel_obj
            try:
                normalized_rel = target.resolve().relative_to(ledger_root).as_posix()
            except ValueError as exc:
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Run {run_id!r}, candidate {candidate_id!r} {field_name} "
                    f"{rel_path_raw!r} escapes ledger_repo {self.ledger_repo_dir}"
                ) from exc
            if not target.is_file():
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Run {run_id!r}, candidate {candidate_id!r} {field_name} "
                    f"{rel_path_raw!r} does not exist in {self.ledger_repo_dir}"
                )
            entries.append((run_id, candidate_id, field_name, normalized_rel, target))

        for run in self.db.list_runs():
            for cand in self.db.list_candidates_for_run(run.run_id):
                for rev in self.db.list_cloud_reviews(cand.candidate_id):
                    _validate_ref(
                        run.run_id,
                        cand.candidate_id,
                        "cloud_reviews.raw_review_path",
                        rev.raw_review_path,
                    )
                ev = self.db.get_independent_evaluation(cand.candidate_id)
                if ev is not None:
                    _validate_ref(
                        run.run_id,
                        cand.candidate_id,
                        "independent_evaluations.evaluator_log_path",
                        ev.evaluator_log_path,
                    )
        return entries

    def _collect_existing_candidate_patch_files(
        self,
    ) -> list[tuple[str, str, str, str, Path]]:
        """Collect existing ledger-relative candidate patch files without failing on missing refs (SR-21 / SWARM-12)."""
        ledger_root = self.ledger_repo_dir.resolve()
        entries: list[tuple[str, str, str, str, Path]] = []
        for run in self.db.list_runs():
            for cand in self.db.list_candidates_for_run(run.run_id):
                rel_str = (cand.patch_path or "").strip()
                if not rel_str:
                    continue
                rel_obj = Path(rel_str)
                if rel_obj.is_absolute():
                    continue
                target = self.ledger_repo_dir / rel_obj
                if not target.is_file():
                    continue
                try:
                    normalized_rel = target.resolve().relative_to(ledger_root).as_posix()
                except ValueError:
                    continue
                entries.append(
                    (
                        run.run_id,
                        cand.candidate_id,
                        "candidates.patch_path",
                        normalized_rel,
                        target,
                    )
                )
        return entries

    def _sweep_and_verify_tracked_evidence_files(self) -> None:
        """Sweep untracked DB-referenced evidence files into a dedicated commit and verify tracking."""
        if not (self.ledger_repo_dir / ".git").exists():
            raise LedgerIntegrityError(
                f"FAIL-CLOSED: Git ledger_repo does not exist at {self.ledger_repo_dir}"
            )
        evidence_entries = (
            self._collect_existing_evidence_files()
            + self._collect_existing_candidate_patch_files()
        )
        if not evidence_entries:
            return
        tracked_files = self._list_tracked_files()
        untracked_paths: list[Path] = []
        seen_untracked: set[str] = set()
        for _run_id, _cand_id, _field_name, normalized_rel, target in evidence_entries:
            if normalized_rel not in tracked_files and normalized_rel not in seen_untracked:
                seen_untracked.add(normalized_rel)
                untracked_paths.append(target)
        if untracked_paths:
            self.commit_ledger(
                "evidence: commit DB-referenced evidence files",
                paths=untracked_paths,
            )
            tracked_files = self._list_tracked_files()
        for run_id, cand_id, field_name, normalized_rel, _target in evidence_entries:
            if normalized_rel not in tracked_files:
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Run {run_id!r}, candidate {cand_id!r} {field_name} "
                    f"{normalized_rel!r} is not tracked by Git in {self.ledger_repo_dir}"
                )

    def sync_backups(self, git_sha: str) -> Path | None:
        """Phase 3: Sweep DB-referenced evidence files, push Git mirror, then snapshot SQLite."""
        self._sweep_and_verify_tracked_evidence_files()
        if self.mirror_git_remote:
            assert_not_production_repo(self.mirror_git_remote)
            self.verify_integrity_fail_closed()
            ok_ff, ff_reason = check_mirror_refs_fast_forward(
                self.ledger_repo_dir, self.mirror_git_remote
            )
            if not ok_ff:
                raise LedgerIntegrityError(
                    f"FAIL-CLOSED: Refusing mirror push to {self.mirror_git_remote!r}: {ff_reason}"
                )
            self._git("push", "--mirror", self.mirror_git_remote)
        if self.sqlite_backup_dir:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap_name = f"{ts}_{git_sha[:12]}.db"
            snap_path = self.sqlite_backup_dir / snap_name
            return self.db.backup_to(snap_path)
        return None

    def verify_integrity_fail_closed(self) -> list[str]:
        """Verify every run's ledger_git_sha and existence of DB-referenced evidence files.

        Per DEPLOYMENT.md 3.2, AT-14, and SR-20 (SWARM-ADV-18):
        1. ledger_repo must exist and every run's ledger_git_sha must exist in Git and be an
           ancestor of ledger HEAD.
        2. Every cloud_reviews.raw_review_path and independent_evaluations.evaluator_log_path
           referenced by DB rows must exist in ledger_repo (untracked-but-present files are
           allowed here so crash-window resume/reconcile per SR-12/ADV-4 remains valid;
           tracking before mirror/snapshot export is enforced by sync_backups).
        Otherwise raise LedgerIntegrityError immediately (Fail-Closed).
        """
        if not (self.ledger_repo_dir / ".git").exists():
            raise LedgerIntegrityError(
                f"FAIL-CLOSED: Git ledger_repo does not exist at {self.ledger_repo_dir}"
            )
        checked: list[str] = []
        for run in self.db.list_runs():
            if run.ledger_git_sha:
                if not self.commit_exists(run.ledger_git_sha):
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Run {run.run_id!r} references ledger_git_sha "
                        f"{run.ledger_git_sha!r} which does not exist in {self.ledger_repo_dir}"
                    )
                if not self.is_ancestor_of_head(run.ledger_git_sha):
                    raise LedgerIntegrityError(
                        f"FAIL-CLOSED: Run {run.run_id!r} references ledger_git_sha "
                        f"{run.ledger_git_sha!r} which is not an ancestor of ledger HEAD in {self.ledger_repo_dir}"
                    )
                checked.append(run.ledger_git_sha)
        self._collect_existing_evidence_files()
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
