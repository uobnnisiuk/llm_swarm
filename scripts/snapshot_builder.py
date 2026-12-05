#!/usr/bin/env python3
"""History-stripped snapshot builder and leakage scanner.

Reference: DESIGN.md Section 1, EXPERIMENT_PROTOCOL.md Section 3, ACCEPTANCE_TESTS.md AT-02.
IMPORTANT: Always operates strictly READ-ONLY on source repositories.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import tarfile
import tempfile
from pathlib import Path


def build_stripped_tarball(source_repo: Path, base_sha: str, output_tar: Path) -> Path:
    """Export a clean history-stripped tarball from source_repo@base_sha using git archive."""
    output_tar.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["git", "-C", str(source_repo), "archive", "--format=tar", base_sha],
        capture_output=True,
        check=True,
    )
    output_tar.write_bytes(res.stdout)
    return output_tar


def materialize_isolated_workspace(
    snapshot_tar: Path,
    workspace_dir: Path,
    *,
    commit_message: str = "chore: isolated task base snapshot",
) -> str:
    """Extract a history-stripped tarball into workspace_dir and initialize a single orphan commit.

    Returns the isolated initial commit SHA (unrelated to upstream git history).
    """
    workspace_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(snapshot_tar, "r:*") as tf:
        # Safe extraction: reject absolute paths or parent traversal
        for member in tf.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe tar member path: {member.name!r}")
        tf.extractall(path=workspace_dir, filter="data")

    if (workspace_dir / ".git").exists():
        raise RuntimeError("Snapshot tarball unexpectedly contained .git directory")

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(workspace_dir), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    _git("init", "-b", "main")
    _git("config", "user.name", "swarm-snapshot")
    _git("config", "user.email", "swarm-snapshot@localhost")
    _git("add", "-A")
    _git("commit", "-m", commit_message)
    return _git("rev-parse", "HEAD").stdout.strip()


def verify_single_commit_history(workspace_dir: Path) -> tuple[bool, int]:
    """Verify git log --all has exactly 1 commit and zero remotes."""
    rev_list = subprocess.run(
        ["git", "-C", str(workspace_dir), "rev-list", "--all", "--count"],
        capture_output=True,
        text=True,
        check=True,
    )
    count = int(rev_list.stdout.strip())
    remotes = subprocess.run(
        ["git", "-C", str(workspace_dir), "remote"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return (count == 1 and remotes == ""), count


def scan_text_for_leakage(text: str, forbidden_terms: list[str]) -> list[str]:
    """Return any forbidden terms found (case-insensitive) in text."""
    lower = text.lower()
    hits: list[str] = []
    for term in forbidden_terms:
        if term and term.lower() in lower:
            hits.append(term)
    return hits


def scan_workspace_for_leakage(
    workspace_dir: Path, forbidden_terms: list[str]
) -> list[tuple[str, str]]:
    """Scan workspace filenames and git commit messages for forbidden leakage terms."""
    findings: list[tuple[str, str]] = []
    if not forbidden_terms:
        return findings

    # Check git log messages
    log_text = subprocess.run(
        ["git", "-C", str(workspace_dir), "log", "--all", "--format=%B"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for hit in scan_text_for_leakage(log_text, forbidden_terms):
        findings.append(("git-log", hit))

    # Check file names (excluding .git)
    for p in workspace_dir.rglob("*"):
        if ".git" in p.parts:
            continue
        rel = str(p.relative_to(workspace_dir))
        for hit in scan_text_for_leakage(rel, forbidden_terms):
            findings.append((rel, hit))

    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a history-stripped snapshot tarball from a read-only git repo."
    )
    parser.add_argument("--source-repo", required=True, type=Path)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--output-tar", required=True, type=Path)
    parser.add_argument("--verify", action="store_true", help="Verify extracted workspace")
    parser.add_argument(
        "--forbid",
        action="append",
        default=[],
        help="Forbidden leakage term to scan when --verify is enabled (repeatable)",
    )
    args = parser.parse_args(argv)

    tar_path = build_stripped_tarball(args.source_repo, args.base_sha, args.output_tar)
    print(f"Wrote stripped snapshot: {tar_path}")

    if args.verify:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir) / "ws"
            iso_sha = materialize_isolated_workspace(tar_path, ws)
            ok, count = verify_single_commit_history(ws)
            if not ok:
                raise SystemExit(f"Verification failed: commit_count={count}")
            leaks = scan_workspace_for_leakage(ws, args.forbid)
            if leaks:
                raise SystemExit(f"Leakage detected: {leaks}")
            print(f"Verified single-commit isolated snapshot: {iso_sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
