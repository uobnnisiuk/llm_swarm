"""Gate 1 mechanical verification runner: protected path check (incl. untracked) + CI profile.

Reference: DESIGN.md Section 5, IMPLEMENTATION_PLAN.md Step 2, ACCEPTANCE_TESTS.md AT-04, AT-06.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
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
    r"(^|/)\.editorconfig$",
    r"(^|/)\.globalconfig$",
    r"(^|/)Directory\.Build\.rsp$",
    r"(^|/)global\.json$",
    r"(^|/)nuget\.config$",
    r"\.(csproj|vbproj|fsproj|vcxproj)\.user$",
    r"\.runsettings$",
    r"(^|/)\.config/dotnet-tools\.json$",
    r"(^|/)\.gitignore$",
    r"\.(fsproj|vbproj|vcxproj)$",
)


@dataclass
class ProtectedPathViolation:
    pattern: str
    matched_paths: list[str]


@dataclass
class Gate1Result:
    passed: bool
    exit_code: int
    duration_sec: float | None
    peak_rss_mib: float | None
    oom_killed: bool = False
    timed_out: bool = False
    protected_violation: ProtectedPathViolation | None = None
    failed_step: str | None = None
    error_hash: str | None = None
    error_summary: str = ""
    step_logs: list[dict[str, Any]] = field(default_factory=list)
    memory_measurement_status: str = "unmeasured"
    termination_category: str = "normal"
    non_reproduced_paths: list[str] = field(default_factory=list)
    patch_sha256: str | None = None
    build_artifact_paths: list[str] = field(default_factory=list)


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


def _is_declared_build_artifact(
    path: str,
    pre_state: dict[str, str],
    post_state: dict[str, str],
    artifact_names: frozenset[str],
) -> bool:
    """Return True if path is a NEW path under (or equal to) a declared build artifact directory."""
    if not artifact_names or path in pre_state:
        return False
    parts = path.split("/")
    if any(part in artifact_names for part in parts[:-1]):
        return True
    return post_state.get(path) == "dir" and parts[-1] in artifact_names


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


def build_clean_tree(
    workdir: Path,
    base_sha: str | None,
    patch_text: str,
    dest_dir: Path,
) -> Path:
    """Reconstruct a clean git worktree at base_sha and apply patch_text if non-empty."""
    workdir = Path(workdir)
    dest_dir = Path(dest_dir)
    base_ref = resolve_trusted_base_sha(workdir, base_sha)
    subprocess.run(
        ["git", "clone", "--no-hardlinks", str(workdir), str(dest_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(dest_dir), "checkout", "--detach", base_ref],
        capture_output=True,
        text=True,
        check=True,
    )
    if patch_text:
        subprocess.run(
            ["git", "-C", str(dest_dir), "apply", "--whitespace=nowarn", "-"],
            input=patch_text,
            capture_output=True,
            text=True,
            check=True,
        )
    return dest_dir


def compute_error_hash(step_name: str, exit_code: int, stderr: str, stdout: str) -> str:
    """Compute stable error fingerprint for consecutive identical error detection."""
    tail = (stderr or stdout or "").strip().splitlines()[-10:]
    normalized = f"{step_name}:{exit_code}:" + "\n".join(ln.strip() for ln in tail)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _is_clean_tree_cleanup_error(exc: OSError) -> bool:
    """Return True if an OSError originates from swarm_gate1_clean_ temporary tree cleanup."""
    marker = "swarm_gate1_clean_"
    for attr in (exc.filename, exc.filename2):
        if attr is not None:
            text = (
                attr.decode("utf-8", errors="replace")
                if isinstance(attr, bytes)
                else str(attr)
            )
            if marker in text:
                return True
    return marker in str(exc)


class Gate1Runner:
    """Runs protected path check FIRST, then executes Gate 1 CI profile deterministically."""

    def __init__(
        self,
        backend: ExecutionBackend,
        protected_paths_file: Path,
        *,
        nuget_cache_dir: Path | None = None,
        max_memory_limit_gib: float = 6.0,
        allowed_networks: Sequence[str] = ("none",),
    ) -> None:
        if max_memory_limit_gib <= 0:
            raise ValueError(
                f"max_memory_limit_gib must be > 0, got {max_memory_limit_gib}"
            )
        normalized_networks = frozenset(
            str(net).strip() for net in allowed_networks if str(net).strip()
        )
        if not normalized_networks:
            raise ValueError("allowed_networks must contain at least one network mode")
        self.backend = backend
        self.protected_paths_file = Path(protected_paths_file)
        self.nuget_cache_dir = nuget_cache_dir
        self.max_memory_limit_gib = float(max_memory_limit_gib)
        self.allowed_networks = normalized_networks

    def run(
        self,
        workdir: Path,
        profile_path: Path,
        *,
        step_timeout_sec: float | None = None,
        run_deadline_monotonic: float | None = None,
        run_budget_sec: float | None = None,
        base_sha: str | None = None,
        patch_text: str | None = None,
    ) -> Gate1Result:
        try:
            return self._run_impl(
                workdir,
                profile_path,
                step_timeout_sec=step_timeout_sec,
                run_deadline_monotonic=run_deadline_monotonic,
                run_budget_sec=run_budget_sec,
                base_sha=base_sha,
                patch_text=patch_text,
            )
        except OSError as exc:
            if not _is_clean_tree_cleanup_error(exc):
                raise
            msg = (
                "[GATE1_FAIL:CLEAN_TREE_CLEANUP_FAILED] "
                f"Clean tree cleanup failed and was classified as an operational failure: {exc}"
            )
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="clean_tree_cleanup",
                error_hash=compute_error_hash("clean_tree_cleanup", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

    def _run_impl(
        self,
        workdir: Path,
        profile_path: Path,
        *,
        step_timeout_sec: float | None = None,
        run_deadline_monotonic: float | None = None,
        run_budget_sec: float | None = None,
        base_sha: str | None = None,
        patch_text: str | None = None,
    ) -> Gate1Result:
        workdir = Path(workdir)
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
                peak_rss_mib=None,
                protected_violation=violation,
                failed_step="protected_path_check",
                error_hash=compute_error_hash(
                    "protected_path_check", PROTECTED_PATH_EXIT_CODE, msg, ""
                ),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        profile = load_yaml_file(profile_path)
        base_env = {str(k): str(v) for k, v in (profile.get("environment") or {}).items()}
        container_opts = profile.get("container_options") or {}
        if not isinstance(container_opts, dict):
            msg = f"[GATE1_FAIL:INVALID_CONTAINER_OPTIONS] container_options must be a mapping: {profile_path}"
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        try:
            mem_gib = float(
                container_opts.get("memory_limit_gib", self.max_memory_limit_gib)
            )
        except (TypeError, ValueError):
            msg = (
                "[GATE1_FAIL:PROFILE_LIMIT_EXCEEDED] "
                f"Invalid container_options.memory_limit_gib={container_opts.get('memory_limit_gib')!r}"
            )
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        if mem_gib <= 0 or mem_gib > self.max_memory_limit_gib:
            msg = (
                "[GATE1_FAIL:PROFILE_LIMIT_EXCEEDED] "
                f"Gate 1 profile memory_limit_gib={mem_gib} exceeds allowed limit "
                f"{self.max_memory_limit_gib} GiB"
            )
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        if (
            "memory_swap_gib" in container_opts
            and container_opts["memory_swap_gib"] is not None
        ):
            try:
                swap_gib = float(container_opts["memory_swap_gib"])
            except (TypeError, ValueError):
                msg = (
                    "[GATE1_FAIL:PROFILE_LIMIT_EXCEEDED] "
                    f"Invalid container_options.memory_swap_gib={container_opts.get('memory_swap_gib')!r}"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=2,
                    duration_sec=0.0,
                    peak_rss_mib=None,
                    failed_step="profile_validation",
                    error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                    error_summary=msg,
                    termination_category="non_zero_exit",
                )
            if swap_gib <= 0 or swap_gib > self.max_memory_limit_gib:
                msg = (
                    "[GATE1_FAIL:PROFILE_LIMIT_EXCEEDED] "
                    f"Gate 1 profile memory_swap_gib={swap_gib} exceeds allowed limit "
                    f"{self.max_memory_limit_gib} GiB"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=2,
                    duration_sec=0.0,
                    peak_rss_mib=None,
                    failed_step="profile_validation",
                    error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                    error_summary=msg,
                    termination_category="non_zero_exit",
                )

        network = str(container_opts.get("network", "none")).strip()
        if network not in self.allowed_networks:
            msg = (
                "[GATE1_FAIL:PROFILE_NETWORK_FORBIDDEN] "
                f"Gate 1 profile network={network!r} is not allowed "
                f"(allowed={sorted(self.allowed_networks)})"
            )
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        steps = profile.get("steps")
        if not isinstance(steps, list) or len(steps) == 0:
            msg = f"[GATE1_FAIL:EMPTY_PROFILE_STEPS] Gate 1 profile has no steps: {profile_path}"
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="profile_validation",
                error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        raw_artifact_dirs = profile.get("build_artifact_dirs")
        if raw_artifact_dirs is None:
            artifact_names: frozenset[str] = frozenset()
        else:
            if not isinstance(raw_artifact_dirs, list) or any(
                not isinstance(entry, str)
                or not entry.strip()
                or "/" in entry
                or "\\" in entry
                or entry in (".", "..")
                for entry in raw_artifact_dirs
            ):
                msg = (
                    "[GATE1_FAIL:INVALID_BUILD_ARTIFACT_DIRS] "
                    f"build_artifact_dirs must be a list of single non-empty directory names: {profile_path}"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=2,
                    duration_sec=0.0,
                    peak_rss_mib=None,
                    failed_step="profile_validation",
                    error_hash=compute_error_hash("profile_validation", 2, msg, ""),
                    error_summary=msg,
                    termination_category="non_zero_exit",
                )
            artifact_names = frozenset(raw_artifact_dirs)

        try:
            if patch_text is None:
                effective_patch_text, effective_patch_sha256 = extract_candidate_patch(
                    workdir, base_sha=base_sha
                )
            else:
                effective_patch_text = patch_text
                effective_patch_sha256 = hashlib.sha256(
                    effective_patch_text.encode("utf-8")
                ).hexdigest()
            candidate_state = snapshot_workdir_state(workdir)
        except (ValueError, subprocess.CalledProcessError, OSError) as exc:
            msg = (
                "[GATE1_FAIL:CLEAN_TREE_BUILD_FAILED] "
                f"Failed to extract candidate patch or snapshot workdir: {exc}"
            )
            return Gate1Result(
                passed=False,
                exit_code=2,
                duration_sec=0.0,
                peak_rss_mib=None,
                failed_step="clean_tree_build",
                error_hash=compute_error_hash("clean_tree_build", 2, msg, ""),
                error_summary=msg,
                termination_category="non_zero_exit",
            )

        with tempfile.TemporaryDirectory(prefix="swarm_gate1_clean_") as clean_tmp:
            clean_dir = Path(clean_tmp) / "repo"
            try:
                build_clean_tree(workdir, base_sha, effective_patch_text, clean_dir)
                pre_state = snapshot_workdir_state(clean_dir)
            except (ValueError, subprocess.CalledProcessError, OSError) as exc:
                msg = (
                    "[GATE1_FAIL:CLEAN_TREE_BUILD_FAILED] "
                    f"Failed to build clean tree from base + patch: {exc}"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=2,
                    duration_sec=0.0,
                    peak_rss_mib=None,
                    failed_step="clean_tree_build",
                    error_hash=compute_error_hash("clean_tree_build", 2, msg, ""),
                    error_summary=msg,
                    termination_category="non_zero_exit",
                    patch_sha256=effective_patch_sha256,
                )

            non_reproduced_paths = [
                p
                for p in diff_workdir_states(candidate_state, pre_state)
                if not (p.startswith("__") and p.endswith("__"))
            ]

            total_duration = 0.0
            peak_rss: float | None = None
            measurement_status = "unmeasured"
            step_logs: list[dict[str, Any]] = []

            now_start = time.monotonic()
            if run_deadline_monotonic is not None:
                effective_deadline: float | None = run_deadline_monotonic
            elif run_budget_sec is not None:
                effective_deadline = now_start + run_budget_sec
            else:
                effective_deadline = None
            initial_budget_remaining: float | None = (
                max(0.0, effective_deadline - now_start)
                if effective_deadline is not None
                else None
            )

            def _remaining_budget_sec() -> float | None:
                if effective_deadline is None:
                    return None
                wall_rem = effective_deadline - time.monotonic()
                if initial_budget_remaining is not None:
                    dur_rem = initial_budget_remaining - total_duration
                    return min(wall_rem, dur_rem)
                return wall_rem

            def _budget_exceeded_result(failed_step: str, phase: str) -> Gate1Result:
                msg = (
                    f"[GATE1_FAIL:RUN_BUDGET_EXCEEDED] "
                    f"Run wall-clock budget exceeded {phase} step '{failed_step}'"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=124,
                    duration_sec=round(total_duration, 4),
                    peak_rss_mib=round(peak_rss, 2) if peak_rss is not None else None,
                    timed_out=True,
                    failed_step=failed_step,
                    error_hash=compute_error_hash(failed_step, 124, msg, ""),
                    error_summary=msg,
                    step_logs=step_logs,
                    memory_measurement_status=measurement_status,
                    termination_category="timeout",
                    non_reproduced_paths=non_reproduced_paths,
                    patch_sha256=effective_patch_sha256,
                )

            try:
                for step in steps:
                    name = str(step["name"])
                    cmd = str(step["command"])

                    rem_before = _remaining_budget_sec()
                    if rem_before is not None and rem_before <= 0:
                        return _budget_exceeded_result(name, "before")

                    if rem_before is not None and step_timeout_sec is not None:
                        effective_timeout: float | None = min(rem_before, step_timeout_sec)
                    elif rem_before is not None:
                        effective_timeout = rem_before
                    else:
                        effective_timeout = step_timeout_sec

                    step_env = dict(base_env)
                    for k, v in (step.get("env") or {}).items():
                        step_env[str(k)] = str(v)

                    res: CommandResult = self.backend.run_command(
                        workdir=clean_dir,
                        command=cmd,
                        env=step_env,
                        timeout_sec=effective_timeout,
                        memory_limit_gib=mem_gib,
                        network=network,
                        nuget_cache_dir=self.nuget_cache_dir,
                    )
                    total_duration += res.duration_sec
                    if res.peak_rss_mib is not None:
                        peak_rss = (
                            res.peak_rss_mib
                            if peak_rss is None
                            else max(peak_rss, res.peak_rss_mib)
                        )
                        measurement_status = res.memory_measurement_status
                    step_logs.append(
                        {
                            "name": name,
                            "command": cmd,
                            "exit_code": res.exit_code,
                            "duration_sec": res.duration_sec,
                            "peak_rss_mib": res.peak_rss_mib,
                            "memory_measurement_status": res.memory_measurement_status,
                            "oom_killed": res.oom_killed,
                            "oom_kill_count": res.oom_kill_count,
                            "termination_category": res.termination_category,
                            "container_id": res.container_id,
                            "container_cleanup_ok": res.container_cleanup_ok,
                            "container_cleanup_detail": res.container_cleanup_detail,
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
                            peak_rss_mib=round(peak_rss, 2) if peak_rss is not None else None,
                            oom_killed=res.oom_killed,
                            timed_out=(res.exit_code == 124),
                            failed_step=name,
                            error_hash=err_hash,
                            error_summary=(res.stderr or res.stdout or f"step {name} failed")[-1000:],
                            step_logs=step_logs,
                            memory_measurement_status=measurement_status,
                            termination_category=res.termination_category,
                            non_reproduced_paths=non_reproduced_paths,
                            patch_sha256=effective_patch_sha256,
                        )

                    rem_after = _remaining_budget_sec()
                    if rem_after is not None and rem_after < 0:
                        return _budget_exceeded_result(name, "after")
            finally:
                for rel_cleanup in profile.get("cleanup_after_run") or []:
                    target = (clean_dir / str(rel_cleanup)).resolve()
                    if clean_dir.resolve() in target.parents and target.exists():
                        shutil.rmtree(target, ignore_errors=True)

            post_state = snapshot_workdir_state(clean_dir)
            raw_changed_paths = diff_workdir_states(pre_state, post_state)
            build_artifact_paths: list[str] = []
            changed_paths: list[str] = []
            for p in raw_changed_paths:
                if _is_declared_build_artifact(p, pre_state, post_state, artifact_names):
                    build_artifact_paths.append(p)
                else:
                    changed_paths.append(p)
            build_artifact_paths.sort()
            if changed_paths:
                msg = (
                    "[GATE1_FAIL:WORKDIR_STATE_MISMATCH] "
                    f"workdir changed during Gate 1 execution: {','.join(changed_paths[:20])}"
                )
                return Gate1Result(
                    passed=False,
                    exit_code=WORKDIR_MISMATCH_EXIT_CODE,
                    duration_sec=round(total_duration, 4),
                    peak_rss_mib=round(peak_rss, 2) if peak_rss is not None else None,
                    failed_step="workdir_consistency_check",
                    error_hash=compute_error_hash(
                        "workdir_consistency_check", WORKDIR_MISMATCH_EXIT_CODE, msg, ""
                    ),
                    error_summary=msg,
                    step_logs=step_logs,
                    memory_measurement_status=measurement_status,
                    termination_category="non_zero_exit",
                    non_reproduced_paths=non_reproduced_paths,
                    patch_sha256=effective_patch_sha256,
                    build_artifact_paths=build_artifact_paths,
                )

            rem_final = _remaining_budget_sec()
            if rem_final is not None and rem_final < 0:
                return _budget_exceeded_result("run_budget_check", "after")

            return Gate1Result(
                passed=True,
                exit_code=0,
                duration_sec=round(total_duration, 4),
                peak_rss_mib=round(peak_rss, 2) if peak_rss is not None else None,
                step_logs=step_logs,
                memory_measurement_status=measurement_status,
                termination_category="normal",
                non_reproduced_paths=non_reproduced_paths,
                patch_sha256=effective_patch_sha256,
                build_artifact_paths=build_artifact_paths,
            )
