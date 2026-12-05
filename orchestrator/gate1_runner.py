"""Gate 1 mechanical verification runner: protected path check (incl. untracked) + CI profile.

Reference: DESIGN.md Section 5, IMPLEMENTATION_PLAN.md Step 2, ACCEPTANCE_TESTS.md AT-04, AT-06.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestrator.config import load_protected_patterns, load_yaml_file
from orchestrator.execution_backend import CommandResult, ExecutionBackend

PROTECTED_PATH_EXIT_CODE = 10
WORKDIR_MISMATCH_EXIT_CODE = 11
BUILTIN_PROTECTED_PATTERNS: tuple[str, ...] = (
    r"(^|/)Directory\.Build\.(props|targets)$",
    r"\.(props|targets)$",
)


@dataclass
class ProtectedPathViolation:
    pattern: str
    matched_paths: list[str]


@dataclass
class Gate1Result:
    passed: bool
    exit_code: int
    duration_sec: float
    peak_rss_mib: float
    oom_killed: bool = False
    timed_out: bool = False
    protected_violation: ProtectedPathViolation | None = None
    failed_step: str | None = None
    error_hash: str | None = None
    error_summary: str = ""
    step_logs: list[dict[str, Any]] = field(default_factory=list)


def resolve_trusted_base_sha(workdir: Path, base_sha: str | None = None) -> str:
    """Resolve and verify the trusted base commit SHA for workdir."""
    if base_sha:
        res = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise ValueError(f"Invalid trusted base commit: {base_sha!r}")
        return res.stdout.strip()

    res = subprocess.run(
        ["git", "-C", str(workdir), "rev-list", "--max-parents=0", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise ValueError(f"Failed to resolve root commit in {workdir}: {res.stderr.strip()}")
    roots = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if len(roots) != 1:
        raise ValueError(
            f"Expected exactly 1 root commit for isolated snapshot, found {len(roots)}"
        )
    return roots[0]


def list_symlinks(workdir: Path) -> list[str]:
    """Return sorted POSIX relative paths of all symbolic links in workdir (excluding .git)."""
    symlinks: list[str] = []
    root_str = str(workdir)
    for dirpath, dirnames, filenames in os.walk(root_str, followlinks=False):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in list(dirnames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                rel = Path(os.path.relpath(full, root_str)).as_posix()
                symlinks.append(rel)
                dirnames.remove(name)
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                rel = Path(os.path.relpath(full, root_str)).as_posix()
                symlinks.append(rel)
    return sorted(set(symlinks))


def list_all_touched_paths(workdir: Path, *, base_sha: str | None = None) -> list[str]:
    """Collect committed, modified, staged, untracked, and ignored files relative to trusted base."""
    base_ref = resolve_trusted_base_sha(workdir, base_sha)
    cmds = [
        ["git", "-C", str(workdir), "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", base_ref],
        ["git", "-C", str(workdir), "-c", "core.quotepath=false", "diff", "--no-renames", "--cached", "--name-only", base_ref],
        ["git", "-C", str(workdir), "-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", base_ref, "HEAD"],
        ["git", "-C", str(workdir), "-c", "core.quotepath=false", "log", "--name-only", "--pretty=format:", f"{base_ref}..HEAD"],
        ["git", "-C", str(workdir), "-c", "core.quotepath=false", "ls-files", "--others"],
    ]
    touched: set[str] = set()
    for cmd in cmds:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        for line in res.stdout.splitlines():
            line = line.strip()
            if line:
                touched.add(line)
    return sorted(touched)


def check_protected_paths(
    workdir: Path,
    protected_paths_file: Path,
    *,
    base_sha: str | None = None,
) -> ProtectedPathViolation | None:
    """Return ProtectedPathViolation if any symlink, nested build config, or protected path is touched."""
    symlinks = list_symlinks(workdir)
    if symlinks:
        return ProtectedPathViolation(pattern="__SYMLINK__", matched_paths=symlinks)

    try:
        touched = list_all_touched_paths(workdir, base_sha=base_sha)
    except (ValueError, subprocess.CalledProcessError) as exc:
        return ProtectedPathViolation(
            pattern="__INVALID_TRUSTED_BASE__",
            matched_paths=[str(exc)],
        )

    for bpat in BUILTIN_PROTECTED_PATTERNS:
        regex = re.compile(bpat, re.IGNORECASE)
        matched = [p for p in touched if regex.search(p)]
        if matched:
            return ProtectedPathViolation(pattern=bpat, matched_paths=matched)

    patterns = load_protected_patterns(protected_paths_file)
    for pattern in patterns:
        regex = re.compile(pattern)
        matched = [p for p in touched if regex.search(p)]
        if matched:
            return ProtectedPathViolation(pattern=pattern, matched_paths=matched)
    return None


def snapshot_workdir_state(workdir: Path) -> dict[str, str]:
    """Capture a complete state fingerprint of workdir (HEAD, index, and all files/dirs/symlinks)."""
    state: dict[str, str] = {}
    head_res = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    state["__HEAD__"] = head_res.stdout.strip()
    tree_res = subprocess.run(
        ["git", "-C", str(workdir), "write-tree"],
        capture_output=True,
        text=True,
        check=True,
    )
    state["__INDEX__"] = tree_res.stdout.strip()

    root_str = str(workdir)
    for dirpath, dirnames, filenames in os.walk(root_str, followlinks=False):
        if ".git" in dirnames:
            dirnames.remove(".git")
        dirnames.sort()
        filenames.sort()
        for name in list(dirnames):
            full = os.path.join(dirpath, name)
            rel = Path(os.path.relpath(full, root_str)).as_posix()
            if os.path.islink(full):
                state[rel] = f"symlink:{os.readlink(full)}"
                dirnames.remove(name)
            else:
                state[rel] = "dir"
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = Path(os.path.relpath(full, root_str)).as_posix()
            if os.path.islink(full):
                state[rel] = f"symlink:{os.readlink(full)}"
            else:
                h = hashlib.sha256()
                with open(full, "rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                state[rel] = f"file:{h.hexdigest()}"
    return state


def diff_workdir_states(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Return sorted keys that were added, removed, or modified between two workdir snapshots."""
    changed: list[str] = []
    all_keys = set(before.keys()) | set(after.keys())
    for key in sorted(all_keys):
        if before.get(key) != after.get(key):
            changed.append(key)
    return changed


def extract_candidate_patch(
    workdir: Path, *, base_sha: str | None = None
) -> tuple[str, str]:
    """Extract unified diff patch (including new non-ignored untracked files) and its SHA-256."""
    base_ref = resolve_trusted_base_sha(workdir, base_sha)
    untracked = subprocess.run(
        ["git", "-C", str(workdir), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    added_intent: list[str] = [p.strip() for p in untracked if p.strip()]
    if added_intent:
        subprocess.run(
            ["git", "-C", str(workdir), "add", "-N", "--", *added_intent],
            capture_output=True,
            text=True,
            check=True,
        )
    try:
        diff_res = subprocess.run(
            ["git", "-C", str(workdir), "diff", base_ref],
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        # Restore index so workdir state remains unchanged
        if added_intent:
            subprocess.run(
                ["git", "-C", str(workdir), "reset", "--", *added_intent],
                capture_output=True,
                text=True,
                check=True,
            )
    patch_text = diff_res.stdout
    patch_sha256 = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()
    return patch_text, patch_sha256


def compute_error_hash(step_name: str, exit_code: int, stderr: str, stdout: str) -> str:
    """Compute stable error fingerprint for consecutive identical error detection."""
    tail = (stderr or stdout or "").strip().splitlines()[-10:]
    normalized = f"{step_name}:{exit_code}:" + "\n".join(ln.strip() for ln in tail)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class Gate1Runner:
    """Runs protected path check FIRST, then executes Gate 1 CI profile deterministically."""

    def __init__(
        self,
        backend: ExecutionBackend,
        protected_paths_file: Path,
        *,
        nuget_cache_dir: Path | None = None,
    ) -> None:
        self.backend = backend
        self.protected_paths_file = Path(protected_paths_file)
        self.nuget_cache_dir = nuget_cache_dir

    def run(
        self,
        workdir: Path,
        profile_path: Path,
        *,
        step_timeout_sec: float | None = None,
        base_sha: str | None = None,
    ) -> Gate1Result:
        # 1. Fail-Fast protected path check BEFORE any build/test command runs
        violation = check_protected_paths(
            workdir, self.protected_paths_file, base_sha=base_sha
        )
        if violation is not None:
            msg = (
                f"[GATE1_FAIL:PROTECTED_PATH_TOUCHED] "
                f"pattern={violation.pattern} matched={','.join(violation.matched_paths)}"
            )
            return Gate1Result(
                passed=False,
                exit_code=PROTECTED_PATH_EXIT_CODE,
                duration_sec=0.0,
                peak_rss_mib=0.0,
                protected_violation=violation,
                failed_step="protected_path_check",
                error_hash=compute_error_hash(
                    "protected_path_check", PROTECTED_PATH_EXIT_CODE, msg, ""
                ),
                error_summary=msg,
            )

        profile = load_yaml_file(profile_path)
        base_env = {str(k): str(v) for k, v in (profile.get("environment") or {}).items()}
        container_opts = profile.get("container_options") or {}
        mem_gib = float(container_opts.get("memory_limit_gib", 6.0))
        network = str(container_opts.get("network", "none"))
        steps = profile.get("steps")
        if not isinstance(steps, list) or len(steps) == 0:
            msg = f"[GATE1_FAIL:EMPTY_PROFILE_STEPS] Gate 1 profile has no steps: {profile_path}"
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=0.0,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
            )

        pre_state = snapshot_workdir_state(workdir)

        total_duration = 0.0
        peak_rss = 0.0
        step_logs: list[dict[str, Any]] = []

        try:
            for step in steps:
                name = str(step["name"])
                cmd = str(step["command"])
                step_env = dict(base_env)
                for k, v in (step.get("env") or {}).items():
                    step_env[str(k)] = str(v)

                res: CommandResult = self.backend.run_command(
                    workdir=workdir,
                    command=cmd,
                    env=step_env,
                    timeout_sec=step_timeout_sec,
                    memory_limit_gib=mem_gib,
                    network=network,
                    nuget_cache_dir=self.nuget_cache_dir,
                )
                total_duration += res.duration_sec
                peak_rss = max(peak_rss, res.peak_rss_mib)
                step_logs.append(
                    {
                        "name": name,
                        "command": cmd,
                        "exit_code": res.exit_code,
                        "duration_sec": res.duration_sec,
                        "peak_rss_mib": res.peak_rss_mib,
                        "oom_killed": res.oom_killed,
                        "stdout_tail": res.stdout[-2000:],
                        "stderr_tail": res.stderr[-2000:],
                    }
                )
                if res.exit_code != 0:
                    err_hash = compute_error_hash(name, res.exit_code, res.stderr, res.stdout)
                    return Gate1Result(
                        passed=False,
                        exit_code=res.exit_code,
                        duration_sec=round(total_duration, 4),
                        peak_rss_mib=round(peak_rss, 2),
                        oom_killed=res.oom_killed,
                        timed_out=(res.exit_code == 124),
                        failed_step=name,
                        error_hash=err_hash,
                        error_summary=(res.stderr or res.stdout or f"step {name} failed")[-1000:],
                        step_logs=step_logs,
                    )
        finally:
            for rel_cleanup in profile.get("cleanup_after_run") or []:
                target = (workdir / str(rel_cleanup)).resolve()
                if workdir.resolve() in target.parents and target.exists():
                    shutil.rmtree(target, ignore_errors=True)

        post_state = snapshot_workdir_state(workdir)
        changed_paths = diff_workdir_states(pre_state, post_state)
        if changed_paths:
            msg = (
                "[GATE1_FAIL:WORKDIR_STATE_MISMATCH] "
                f"workdir changed during Gate 1 execution: {','.join(changed_paths[:20])}"
            )
            return Gate1Result(
                passed=False,
                exit_code=WORKDIR_MISMATCH_EXIT_CODE,
                duration_sec=round(total_duration, 4),
                peak_rss_mib=round(peak_rss, 2),
                failed_step="workdir_consistency_check",
                error_hash=compute_error_hash(
                    "workdir_consistency_check", WORKDIR_MISMATCH_EXIT_CODE, msg, ""
                ),
                error_summary=msg,
                step_logs=step_logs,
            )

        return Gate1Result(
            passed=True,
            exit_code=0,
            duration_sec=round(total_duration, 4),
            peak_rss_mib=round(peak_rss, 2),
            step_logs=step_logs,
        )
