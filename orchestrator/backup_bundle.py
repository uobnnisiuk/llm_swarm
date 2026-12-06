"""Generational backup bundle creation, atomic finalization, transfer receipt verification, and RPO status.

Reference: CG-07 S3 (Backup alignment and generation management).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from orchestrator.config import assert_not_production_repo, compute_freeze_manifest_sha256
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.sync_backup import check_mirror_refs_fast_forward

BACKUP_BUNDLE_SCHEMA_VERSION = "backup-bundle-v1"
BACKUP_RECEIPT_SCHEMA_VERSION = "backup-receipt-v1"
REQUIRED_BUNDLE_FILES: tuple[str, ...] = (
    "git_head.json",
    "swarm.db",
    "freeze_manifest.json",
)


class BackupStatusCode(str, Enum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    UP_TO_DATE = "UP_TO_DATE"
    PENDING_TRANSFER = "PENDING_TRANSFER"
    NEVER_RUN = "NEVER_RUN"
    CONFIRMED = "CONFIRMED"
    TRANSFER_FAILED = "TRANSFER_FAILED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"


def is_remote_rsync_target(target: str) -> bool:
    """Return True if target looks like a remote rsync/SSH spec (e.g. user@host:/path)."""
    stripped = target.strip()
    if stripped.startswith("rsync://"):
        return True
    if stripped.startswith("/") or stripped.startswith("./") or stripped.startswith("../"):
        return False
    # Windows drive letter check (e.g. C:\...)
    if len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha():
        return False
    return ":" in stripped


def resolve_backup_config(node_paths: Mapping[str, Any]) -> dict[str, Any]:
    """Read canonical backup keys from node_paths.yaml (single source of truth)."""
    cp = node_paths.get("control_plane") or {}
    gw = node_paths.get("gateway_and_backup") or {}

    mirror_remote = str(gw.get("backup_git_mirror_remote") or "").strip() or None
    rsync_target = str(gw.get("backup_sqlite_rsync_target") or "").strip() or None
    staging_raw = str(gw.get("backup_staging_dir") or "").strip()

    assert_not_production_repo(mirror_remote)
    assert_not_production_repo(rsync_target)

    if staging_raw:
        staging_dir = Path(staging_raw)
    elif cp.get("base_dir"):
        staging_dir = Path(str(cp["base_dir"])) / "backup_staging"
    elif cp.get("db_path"):
        staging_dir = Path(str(cp["db_path"])).parent / "backup_staging"
    else:
        staging_dir = Path("backup_staging")

    return {
        "backup_git_mirror_remote": mirror_remote,
        "backup_sqlite_rsync_target": rsync_target,
        "backup_staging_dir": staging_dir,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(path, encoded)


@dataclass
class GenerationRecord:
    generation_id: str
    git_head_sha: str
    freeze_manifest_sha256: str
    bundle_sha256: str
    created_at: str
    local_bundle_dir: str
    file_checksums: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "git_head_sha": self.git_head_sha,
            "freeze_manifest_sha256": self.freeze_manifest_sha256,
            "bundle_sha256": self.bundle_sha256,
            "created_at": self.created_at,
            "local_bundle_dir": self.local_bundle_dir,
            "file_checksums": dict(self.file_checksums),
        }


@dataclass
class BackupResult:
    status: str
    confirmed: bool
    generation_id: str | None = None
    git_head_sha: str | None = None
    freeze_manifest_sha256: str | None = None
    bundle_sha256: str | None = None
    receipt_path: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "confirmed": self.confirmed,
            "generation_id": self.generation_id,
            "git_head_sha": self.git_head_sha,
            "freeze_manifest_sha256": self.freeze_manifest_sha256,
            "bundle_sha256": self.bundle_sha256,
            "receipt_path": self.receipt_path,
            "detail": self.detail,
        }


@dataclass
class BackupStatus:
    status: str
    configured: bool
    target: str | None
    mirror_git_remote: str | None
    current_local_git_head: str | None
    last_confirmed_generation: dict[str, Any] | None
    untransferred_generations: list[dict[str, Any]] = field(default_factory=list)
    local_head_unbacked: bool = False
    rpo_zero_assumed: bool = False
    last_attempt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "configured": self.configured,
            "target": self.target,
            "mirror_git_remote": self.mirror_git_remote,
            "current_local_git_head": self.current_local_git_head,
            "last_confirmed_generation": self.last_confirmed_generation,
            "untransferred_generations": list(self.untransferred_generations),
            "untransferred_count": len(self.untransferred_generations),
            "local_head_unbacked": self.local_head_unbacked,
            "rpo_zero_assumed": self.rpo_zero_assumed,
            "last_attempt": self.last_attempt,
        }


class GenerationBackupManager:
    """Manages same-generation atomic backup bundles (Git HEAD + SQLite + freeze manifest)
    with explicit transfer receipt verification and non-zero RPO state tracking.
    """

    def __init__(
        self,
        *,
        db: SwarmDB,
        ledger_repo_dir: Path,
        staging_dir: Path,
        backup_target: str | None = None,
        mirror_git_remote: str | None = None,
    ) -> None:
        self.backup_target = (backup_target or "").strip() or None
        self.mirror_git_remote = (mirror_git_remote or "").strip() or None
        assert_not_production_repo(self.backup_target)
        assert_not_production_repo(self.mirror_git_remote)
        self.db = db
        self.ledger_repo_dir = Path(ledger_repo_dir)
        self.staging_dir = Path(staging_dir)
        self.generations_dir = self.staging_dir / "generations"
        self.state_file = self.staging_dir / "backup_state.json"

    def _current_git_head(self) -> str | None:
        if not (self.ledger_repo_dir / ".git").exists():
            return None
        res = subprocess.run(
            ["git", "-C", str(self.ledger_repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return None
        return res.stdout.strip() or None

    def _ledger_ancestor_shas(self) -> list[str]:
        if not (self.ledger_repo_dir / ".git").exists():
            return []
        res = subprocess.run(
            ["git", "-C", str(self.ledger_repo_dir), "rev-list", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def _load_state(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {
                "last_local_generation": None,
                "last_confirmed_generation": None,
                "local_generations": [],
                "confirmed_generations": [],
                "last_attempt": None,
            }
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        data.setdefault("last_local_generation", None)
        data.setdefault("last_confirmed_generation", None)
        data.setdefault("local_generations", [])
        data.setdefault("confirmed_generations", [])
        data.setdefault("last_attempt", None)
        return data

    def _save_state(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.state_file, state)

    def _record_attempt(
        self,
        *,
        status: str,
        generation_id: str | None,
        detail: str,
    ) -> None:
        state = self._load_state()
        state["last_attempt"] = {
            "status": status,
            "generation_id": generation_id,
            "detail": detail,
            "timestamp": utc_now_iso(),
        }
        self._save_state(state)

    def stage_generation_bundle(
        self,
        *,
        freeze_manifest: Mapping[str, Any],
        generation_id: str | None = None,
    ) -> GenerationRecord:
        """Create a same-generation bundle in a temporary directory and atomically finalize it."""
        git_head_sha = self._current_git_head()
        if not git_head_sha:
            raise RuntimeError(
                f"Cannot stage backup bundle: Git HEAD not found in {self.ledger_repo_dir}"
            )

        freeze_sha = compute_freeze_manifest_sha256(freeze_manifest)
        created_at = utc_now_iso()
        if not generation_id:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            generation_id = f"{ts}_{git_head_sha[:12]}_{secrets.token_hex(3)}"

        self.generations_dir.mkdir(parents=True, exist_ok=True)
        final_dir = self.generations_dir / generation_id
        if final_dir.exists():
            raise FileExistsError(f"Backup generation already exists: {final_dir}")

        tmp_dir = self.staging_dir / f".tmp-{generation_id}-{secrets.token_hex(4)}"
        tmp_dir.mkdir(parents=True, exist_ok=False)
        try:
            # 1. Git HEAD metadata
            git_head_path = tmp_dir / "git_head.json"
            _atomic_write_json(
                git_head_path,
                {
                    "git_head_sha": git_head_sha,
                    "ledger_ancestor_shas": self._ledger_ancestor_shas(),
                    "recorded_at": created_at,
                },
            )

            # 2. Consistent SQLite snapshot copy
            sqlite_copy_path = tmp_dir / "swarm.db"
            self.db.backup_to(sqlite_copy_path)

            # 3. Freeze manifest copy
            freeze_path = tmp_dir / "freeze_manifest.json"
            _atomic_write_json(freeze_path, dict(freeze_manifest))

            # 4. Bundle manifest with per-file SHA-256 checksums and sizes
            file_entries: dict[str, dict[str, Any]] = {}
            file_checksums: dict[str, str] = {}
            for fname in REQUIRED_BUNDLE_FILES:
                fpath = tmp_dir / fname
                digest = _sha256_file(fpath)
                file_checksums[fname] = digest
                file_entries[fname] = {
                    "sha256": digest,
                    "size_bytes": fpath.stat().st_size,
                }

            manifest_payload = {
                "schema_version": BACKUP_BUNDLE_SCHEMA_VERSION,
                "generation_id": generation_id,
                "created_at": created_at,
                "git_head_sha": git_head_sha,
                "freeze_manifest_sha256": freeze_sha,
                "files": file_entries,
            }
            manifest_path = tmp_dir / "bundle_manifest.json"
            _atomic_write_json(manifest_path, manifest_payload)
            bundle_sha256 = _sha256_file(manifest_path)

            # Atomic directory rename into generations/<generation_id>
            os.replace(tmp_dir, final_dir)
        except Exception:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        record = GenerationRecord(
            generation_id=generation_id,
            git_head_sha=git_head_sha,
            freeze_manifest_sha256=freeze_sha,
            bundle_sha256=bundle_sha256,
            created_at=created_at,
            local_bundle_dir=str(final_dir),
            file_checksums=file_checksums,
        )
        state = self._load_state()
        state["local_generations"].append(record.to_dict())
        state["last_local_generation"] = record.to_dict()
        self._save_state(state)
        return record

    @staticmethod
    def verify_bundle_directory(
        bundle_dir: Path,
        *,
        expected_bundle_sha256: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Verify all files in a bundle directory match bundle_manifest.json checksums."""
        manifest_path = Path(bundle_dir) / "bundle_manifest.json"
        if not manifest_path.is_file():
            return False, "bundle_manifest.json missing", None

        actual_bundle_sha = _sha256_file(manifest_path)
        if expected_bundle_sha256 is not None and actual_bundle_sha != expected_bundle_sha256:
            return (
                False,
                f"bundle_manifest.json checksum mismatch: expected {expected_bundle_sha256}, got {actual_bundle_sha}",
                None,
            )

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return False, f"bundle_manifest.json parse error: {exc}", None

        if manifest.get("schema_version") != BACKUP_BUNDLE_SCHEMA_VERSION:
            return False, f"unsupported schema_version: {manifest.get('schema_version')!r}", None

        files_meta = manifest.get("files")
        if not isinstance(files_meta, dict):
            return False, "bundle_manifest.json missing 'files' mapping", None

        for req_name in REQUIRED_BUNDLE_FILES:
            if req_name not in files_meta:
                return False, f"required bundle file missing from manifest: {req_name}", None

        for fname, meta in files_meta.items():
            fpath = Path(bundle_dir) / fname
            if not fpath.is_file():
                return False, f"missing bundle file: {fname}", None
            actual_sha = _sha256_file(fpath)
            expected_sha = str(meta.get("sha256") or "")
            if actual_sha != expected_sha:
                return (
                    False,
                    f"checksum mismatch for {fname}: expected {expected_sha}, got {actual_sha}",
                    None,
                )
            expected_size = meta.get("size_bytes")
            if expected_size is not None and fpath.stat().st_size != int(expected_size):
                return (
                    False,
                    f"size mismatch for {fname}: expected {expected_size}, got {fpath.stat().st_size}",
                    None,
                )

        try:
            git_head_doc = json.loads((Path(bundle_dir) / "git_head.json").read_text(encoding="utf-8"))
            if git_head_doc.get("git_head_sha") != manifest.get("git_head_sha"):
                return False, "git_head.json does not match bundle_manifest.json git_head_sha", None
            freeze_doc = json.loads(
                (Path(bundle_dir) / "freeze_manifest.json").read_text(encoding="utf-8")
            )
            recomputed_freeze_sha = compute_freeze_manifest_sha256(freeze_doc)
            if recomputed_freeze_sha != manifest.get("freeze_manifest_sha256"):
                return False, "freeze_manifest.json hash does not match bundle_manifest.json", None
        except Exception as exc:
            return False, f"bundle semantic verification error: {exc}", None

        swarm_db_path = (Path(bundle_dir) / "swarm.db").resolve()
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"{swarm_db_path.as_uri()}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT ledger_git_sha FROM runs WHERE ledger_git_sha IS NOT NULL"
            ).fetchall()
            referenced_shas = {str(row[0]) for row in rows if row[0] is not None}
        except Exception as exc:
            return False, f"bundle swarm.db verification error: {exc}", None
        finally:
            if conn is not None:
                conn.close()

        if referenced_shas:
            ancestor_shas = git_head_doc.get("ledger_ancestor_shas")
            if not isinstance(ancestor_shas, list):
                return False, "git_head.json missing valid 'ledger_ancestor_shas' list", None
            ancestor_set = {str(sha) for sha in ancestor_shas}
            missing_shas = sorted(referenced_shas - ancestor_set)
            if missing_shas:
                return (
                    False,
                    f"swarm.db references ledger_git_sha not in git_head.json ledger_ancestor_shas: {', '.join(missing_shas)}",
                    None,
                )

        return True, "verified", manifest

    def _push_git_mirror(self) -> tuple[bool, str]:
        if not self.mirror_git_remote:
            return True, "no mirror_git_remote configured"
        assert_not_production_repo(self.mirror_git_remote)
        ok_ff, ff_reason = check_mirror_refs_fast_forward(
            self.ledger_repo_dir, self.mirror_git_remote
        )
        if not ok_ff:
            return False, ff_reason
        res = subprocess.run(
            ["git", "-C", str(self.ledger_repo_dir), "push", "--mirror", self.mirror_git_remote],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return False, res.stderr.strip() or res.stdout.strip() or f"git push exit {res.returncode}"
        return True, "pushed"

    def _transfer_to_local_target(
        self,
        gen: GenerationRecord,
        *,
        post_transfer_hook: Callable[[Path], None] | None = None,
    ) -> BackupResult:
        assert self.backup_target is not None
        target_root = Path(self.backup_target)
        target_root.mkdir(parents=True, exist_ok=True)
        src_dir = Path(gen.local_bundle_dir)
        target_tmp = target_root / f".tmp-{gen.generation_id}-{secrets.token_hex(4)}"
        final_dest = target_root / gen.generation_id

        try:
            shutil.copytree(src_dir, target_tmp)
            if post_transfer_hook is not None:
                post_transfer_hook(target_tmp)
        except Exception as exc:
            if target_tmp.exists():
                shutil.rmtree(target_tmp, ignore_errors=True)
            detail = f"Transfer to {target_root} failed: {exc}"
            self._record_attempt(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        ok, reason, manifest = self.verify_bundle_directory(
            target_tmp, expected_bundle_sha256=gen.bundle_sha256
        )
        if not ok or manifest is None:
            if target_tmp.exists():
                shutil.rmtree(target_tmp, ignore_errors=True)
            detail = f"Destination receipt verification failed: {reason}"
            self._record_attempt(
                status=BackupStatusCode.VERIFICATION_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.VERIFICATION_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        if final_dest.exists():
            shutil.rmtree(final_dest)
        os.replace(target_tmp, final_dest)

        confirmed_at = utc_now_iso()
        receipt_payload = {
            "schema_version": BACKUP_RECEIPT_SCHEMA_VERSION,
            "generation_id": gen.generation_id,
            "git_head_sha": gen.git_head_sha,
            "freeze_manifest_sha256": gen.freeze_manifest_sha256,
            "bundle_sha256": gen.bundle_sha256,
            "verified_files": dict(gen.file_checksums),
            "confirmed_at": confirmed_at,
            "target": str(final_dest),
        }
        receipt_path = final_dest / "RECEIPT.json"
        _atomic_write_json(receipt_path, receipt_payload)
        receipt_sha256 = _sha256_file(receipt_path)

        self._record_confirmed(
            gen=gen,
            confirmed_at=confirmed_at,
            receipt_path=str(receipt_path),
            receipt_sha256=receipt_sha256,
        )
        return BackupResult(
            status=BackupStatusCode.CONFIRMED.value,
            confirmed=True,
            generation_id=gen.generation_id,
            git_head_sha=gen.git_head_sha,
            freeze_manifest_sha256=gen.freeze_manifest_sha256,
            bundle_sha256=gen.bundle_sha256,
            receipt_path=str(receipt_path),
            detail="Bundle transferred and checksum receipt verified",
        )

    def _transfer_to_remote_rsync_target(self, gen: GenerationRecord) -> BackupResult:
        """Transfer bundle to a remote SSH/rsync target, verify remote checksums, and finalize atomically."""
        assert self.backup_target is not None
        remote_spec = self.backup_target.rstrip("/")
        host_part, _, remote_base = remote_spec.partition(":")
        if not host_part or not remote_base:
            detail = f"Invalid remote rsync target: {self.backup_target!r}"
            self._record_attempt(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        remote_tmp = f"{remote_base}/.tmp-{gen.generation_id}-{secrets.token_hex(4)}"
        remote_final = f"{remote_base}/{gen.generation_id}"
        rsync_cmd = [
            "rsync",
            "-az",
            "--checksum",
            f"{gen.local_bundle_dir.rstrip('/')}/",
            f"{host_part}:{remote_tmp}/",
        ]
        res = subprocess.run(rsync_cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            detail = f"rsync transfer failed ({res.returncode}): {res.stderr.strip()}"
            self._record_attempt(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        # Verify checksums remotely and atomically promote remote_tmp -> remote_final
        check_lines = [
            f"{digest}  {fname}"
            for fname, digest in sorted(gen.file_checksums.items())
        ]
        check_lines.append(f"{gen.bundle_sha256}  bundle_manifest.json")
        check_script = (
            f"cd {shlex.quote(remote_tmp)} && "
            "(sha256sum -c - || shasum -a 256 -c -) && "
            f"mv {shlex.quote(remote_tmp)} {shlex.quote(remote_final)}"
        )
        verify_res = subprocess.run(
            ["ssh", host_part, check_script],
            input="\n".join(check_lines) + "\n",
            capture_output=True,
            text=True,
            check=False,
        )
        if verify_res.returncode != 0:
            subprocess.run(
                ["ssh", host_part, f"rm -rf {shlex.quote(remote_tmp)}"],
                capture_output=True,
                text=True,
                check=False,
            )
            detail = f"Remote checksum verification failed: {verify_res.stderr.strip()}"
            self._record_attempt(
                status=BackupStatusCode.VERIFICATION_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.VERIFICATION_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        confirmed_at = utc_now_iso()
        remote_receipt = f"{host_part}:{remote_final}/bundle_manifest.json"
        self._record_confirmed(
            gen=gen,
            confirmed_at=confirmed_at,
            receipt_path=remote_receipt,
            receipt_sha256=gen.bundle_sha256,
        )
        return BackupResult(
            status=BackupStatusCode.CONFIRMED.value,
            confirmed=True,
            generation_id=gen.generation_id,
            git_head_sha=gen.git_head_sha,
            freeze_manifest_sha256=gen.freeze_manifest_sha256,
            bundle_sha256=gen.bundle_sha256,
            receipt_path=remote_receipt,
            detail="Bundle transferred via rsync and remote checksums verified",
        )

    def _record_confirmed(
        self,
        *,
        gen: GenerationRecord,
        confirmed_at: str,
        receipt_path: str,
        receipt_sha256: str,
    ) -> None:
        state = self._load_state()
        entry = {
            "generation_id": gen.generation_id,
            "git_head_sha": gen.git_head_sha,
            "freeze_manifest_sha256": gen.freeze_manifest_sha256,
            "bundle_sha256": gen.bundle_sha256,
            "confirmed_at": confirmed_at,
            "receipt_path": receipt_path,
            "receipt_sha256": receipt_sha256,
            "target": self.backup_target,
        }
        state["confirmed_generations"].append(entry)
        state["last_confirmed_generation"] = entry
        state["last_attempt"] = {
            "status": BackupStatusCode.CONFIRMED.value,
            "generation_id": gen.generation_id,
            "detail": "Bundle transferred and receipt verified",
            "timestamp": confirmed_at,
        }
        self._save_state(state)

    def transfer_and_confirm(
        self,
        gen: GenerationRecord,
        *,
        post_transfer_hook: Callable[[Path], None] | None = None,
    ) -> BackupResult:
        """Transfer a staged bundle to backup_target and record completion ONLY after receipt verification."""
        if not self.backup_target:
            detail = "backup_sqlite_rsync_target is not configured"
            self._record_attempt(
                status=BackupStatusCode.NOT_CONFIGURED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.NOT_CONFIGURED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        ok_mirror, mirror_msg = self._push_git_mirror()
        if not ok_mirror:
            detail = f"Git mirror push failed: {mirror_msg}"
            self._record_attempt(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                generation_id=gen.generation_id,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.TRANSFER_FAILED.value,
                confirmed=False,
                generation_id=gen.generation_id,
                git_head_sha=gen.git_head_sha,
                freeze_manifest_sha256=gen.freeze_manifest_sha256,
                bundle_sha256=gen.bundle_sha256,
                detail=detail,
            )

        if is_remote_rsync_target(self.backup_target):
            return self._transfer_to_remote_rsync_target(gen)
        return self._transfer_to_local_target(gen, post_transfer_hook=post_transfer_hook)

    def create_and_transfer_bundle(
        self,
        *,
        freeze_manifest: Mapping[str, Any],
        generation_id: str | None = None,
        post_transfer_hook: Callable[[Path], None] | None = None,
    ) -> BackupResult:
        """Stage a same-generation bundle and transfer it with receipt verification.

        If backup_target is not configured, returns NOT_CONFIGURED explicitly (never silent success).
        """
        if not self.backup_target:
            detail = "backup_sqlite_rsync_target is not configured"
            self._record_attempt(
                status=BackupStatusCode.NOT_CONFIGURED.value,
                generation_id=None,
                detail=detail,
            )
            return BackupResult(
                status=BackupStatusCode.NOT_CONFIGURED.value,
                confirmed=False,
                detail=detail,
            )

        gen = self.stage_generation_bundle(
            freeze_manifest=freeze_manifest,
            generation_id=generation_id,
        )
        return self.transfer_and_confirm(gen, post_transfer_hook=post_transfer_hook)

    def get_backup_status(self) -> BackupStatus:
        """Report last receipt-confirmed generation and untransferred generation delta (non-zero RPO)."""
        state = self._load_state()
        current_head = self._current_git_head()
        confirmed_ids = {
            str(g["generation_id"]) for g in state["confirmed_generations"]
        }
        untransferred = [
            dict(g)
            for g in state["local_generations"]
            if str(g["generation_id"]) not in confirmed_ids
        ]
        last_confirmed = state["last_confirmed_generation"]
        local_head_unbacked = bool(
            current_head
            and (
                last_confirmed is None
                or str(last_confirmed.get("git_head_sha") or "") != current_head
            )
        )

        if not self.backup_target:
            status = BackupStatusCode.NOT_CONFIGURED.value
        elif untransferred or local_head_unbacked:
            status = BackupStatusCode.PENDING_TRANSFER.value
        elif last_confirmed is not None:
            status = BackupStatusCode.UP_TO_DATE.value
        else:
            status = BackupStatusCode.NEVER_RUN.value

        return BackupStatus(
            status=status,
            configured=bool(self.backup_target),
            target=self.backup_target,
            mirror_git_remote=self.mirror_git_remote,
            current_local_git_head=current_head,
            last_confirmed_generation=last_confirmed,
            untransferred_generations=untransferred,
            local_head_unbacked=local_head_unbacked,
            rpo_zero_assumed=False,
            last_attempt=state.get("last_attempt"),
        )
