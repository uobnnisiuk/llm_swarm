"""ExecutionBackend abstraction for Mode A (EVO-X3) and Mode B (K8 Plus build split).

Reference: DESIGN.md Section 2, IMPLEMENTATION_PLAN.md Step 2, ACCEPTANCE_TESTS.md AT-07, AT-08.
"""

from __future__ import annotations

import abc
import hashlib
import os
import shlex
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator.models import BudgetsConfig, ExecutionMode

LOCAL_HOST_ALIASES: frozenset[str] = frozenset({"", "localhost", "127.0.0.1", "::1"})
CONTAINER_STOP_TIMEOUT_SEC = 5
CLEANUP_COMMAND_TIMEOUT_SEC = 30.0
SYNC_COMMAND_TIMEOUT_SEC = 300.0


@dataclass(frozen=True)
class PathMapping:
    """Maps a control-plane path prefix to an execution-node POSIX path prefix."""

    control_prefix: str
    remote_prefix: str


@dataclass
class _RawExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool = False


CommandExecutor = Callable[
    [list[str], Path | None, dict[str, str] | None, float | None],
    _RawExecResult,
]
CgroupReader = Callable[[str], tuple[str | None, str | None]]


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    peak_rss_mib: float | None
    oom_killed: bool
    command_rendered: str
    memory_measurement_status: str = "unmeasured"
    oom_kill_count: int | None = None
    termination_category: str = "normal"
    container_id: str | None = None
    container_cleanup_ok: bool = True
    container_cleanup_detail: str = ""
    execution_host: str | None = None


def parse_path_mappings(raw_mappings: Any) -> tuple[PathMapping, ...]:
    """Parse node path_mappings config into normalized PathMapping entries (longest prefix first)."""
    if not raw_mappings:
        return ()

    items: list[PathMapping] = []
    if isinstance(raw_mappings, Mapping):
        for ctrl, rem in raw_mappings.items():
            ctrl_s = PurePosixPath(str(ctrl)).as_posix().rstrip("/") or "/"
            rem_s = PurePosixPath(str(rem)).as_posix().rstrip("/") or "/"
            items.append(PathMapping(control_prefix=ctrl_s, remote_prefix=rem_s))
    elif isinstance(raw_mappings, Sequence) and not isinstance(raw_mappings, (str, bytes)):
        for entry in raw_mappings:
            if isinstance(entry, PathMapping):
                ctrl_s = PurePosixPath(entry.control_prefix).as_posix().rstrip("/") or "/"
                rem_s = PurePosixPath(entry.remote_prefix).as_posix().rstrip("/") or "/"
                items.append(PathMapping(control_prefix=ctrl_s, remote_prefix=rem_s))
            elif isinstance(entry, Mapping):
                ctrl_val = entry.get("control") or entry.get("control_prefix")
                rem_val = entry.get("remote") or entry.get("remote_prefix")
                if not ctrl_val or not rem_val:
                    raise ValueError(f"Invalid path_mappings entry: {entry!r}")
                ctrl_s = PurePosixPath(str(ctrl_val)).as_posix().rstrip("/") or "/"
                rem_s = PurePosixPath(str(rem_val)).as_posix().rstrip("/") or "/"
                items.append(PathMapping(control_prefix=ctrl_s, remote_prefix=rem_s))
            else:
                raise ValueError(f"Unsupported path_mappings entry: {entry!r}")
    else:
        raise ValueError(f"Unsupported path_mappings format: {raw_mappings!r}")

    items.sort(key=lambda m: len(m.control_prefix), reverse=True)
    return tuple(items)


def map_control_path_to_remote(
    local_path: Path | str,
    mappings: Sequence[PathMapping],
    *,
    remote_fallback_root: str | None = None,
) -> PurePosixPath:
    """Translate a control-plane path to an execution-node POSIX path without assuming identical paths."""
    local_posix = Path(local_path).resolve().as_posix()
    for mapping in mappings:
        ctrl = mapping.control_prefix.rstrip("/")
        if not ctrl:
            rel = local_posix.lstrip("/")
            return PurePosixPath(mapping.remote_prefix) / rel if rel else PurePosixPath(mapping.remote_prefix)
        if local_posix == ctrl:
            return PurePosixPath(mapping.remote_prefix)
        if local_posix.startswith(ctrl + "/"):
            rel = local_posix[len(ctrl) + 1 :]
            return PurePosixPath(mapping.remote_prefix) / rel

    if remote_fallback_root:
        digest = hashlib.sha256(local_posix.encode("utf-8")).hexdigest()[:12]
        leaf = PurePosixPath(local_posix).name or "workdir"
        return PurePosixPath(remote_fallback_root) / f"sync-{digest}-{leaf}"

    raise ValueError(
        f"No remote path mapping configured for control-plane path: {local_posix}"
    )


def parse_cgroup_memory_metrics(
    memory_peak_text: str | None,
    memory_events_text: str | None,
) -> tuple[float | None, int | None]:
    """Parse container cgroup memory.peak (bytes -> MiB) and memory.events (oom_kill count)."""
    peak_mib: float | None = None
    if memory_peak_text is not None:
        raw_peak = memory_peak_text.strip()
        if raw_peak.isdigit():
            peak_mib = round(int(raw_peak) / (1024.0 * 1024.0), 2)

    oom_kill_count: int | None = None
    if memory_events_text is not None:
        for line in memory_events_text.splitlines():
            parts = line.strip().split()
            if len(parts) == 2 and parts[0] == "oom_kill" and parts[1].isdigit():
                oom_kill_count = int(parts[1])
                break

    return peak_mib, oom_kill_count


def classify_termination(
    *,
    exit_code: int,
    timed_out: bool,
    oom_killed: bool,
) -> str:
    """Classify process/container termination without equating bare exit 137 to OOM."""
    if timed_out:
        return "timeout"
    if oom_killed:
        return "oom_killed"
    if exit_code == 137:
        return "killed_unclassified"
    if exit_code == 0:
        return "normal"
    return "non_zero_exit"


def _run_raw_argv(
    argv: list[str],
    cwd: Path | None,
    env: dict[str, str] | None = None,
    timeout_sec: float | None = None,
) -> _RawExecResult:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return _RawExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_sec=round(time.monotonic() - start, 4),
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - start, 4)
        out = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        return _RawExecResult(
            exit_code=124,
            stdout=out,
            stderr=f"Command timed out after {timeout_sec}s",
            duration_sec=elapsed,
            timed_out=True,
        )


def _is_container_absent_stderr(stderr: str) -> bool:
    lowered = stderr.lower()
    return (
        "no such container" in lowered
        or "no container with name or id" in lowered
        or "is not running" in lowered
    )


class ExecutionBackend(abc.ABC):
    """Abstract execution backend for Gate 1 & Independent Evaluation commands."""

    mode_name: str

    @abc.abstractmethod
    def build_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> list[str]:
        """Return the concrete argv command that would be executed (enables dry-run inspection)."""

    @abc.abstractmethod
    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        """Execute a command in the isolated environment and capture timing/cgroup/OOM status."""


class LocalContainerBackend(ExecutionBackend):
    """Local Docker/Podman container runner with cgroup accounting and guaranteed cleanup."""

    def __init__(
        self,
        *,
        mode_name: str = ExecutionMode.MODE_A_EVO.value,
        runtime: str = "docker",
        image: str = "mcr.microsoft.com/dotnet/sdk:8.0",
        default_nuget_cache_dir: Path | None = None,
        default_memory_limit_gib: float = 6.0,
        execution_host: str = "localhost",
        command_executor: CommandExecutor | None = None,
        cgroup_reader: CgroupReader | None = None,
    ) -> None:
        self.mode_name = mode_name
        self.runtime = runtime
        self.image = image
        self.default_nuget_cache_dir = default_nuget_cache_dir
        self.default_memory_limit_gib = default_memory_limit_gib
        self.execution_host = execution_host
        self._exec: CommandExecutor = command_executor or _run_raw_argv
        self._cgroup_reader = cgroup_reader
        self.cleanup_records: list[dict[str, Any]] = []

    def build_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
        container_name: str | None = None,
        resolve_host_paths: bool = True,
    ) -> list[str]:
        mem_gib = memory_limit_gib if memory_limit_gib is not None else self.default_memory_limit_gib
        mem_mb = max(64, int(round(mem_gib * 1024)))
        cache_dir = nuget_cache_dir if nuget_cache_dir is not None else self.default_nuget_cache_dir

        if resolve_host_paths:
            workdir_mount = str(Path(workdir).resolve())
            cache_mount = str(Path(cache_dir).resolve()) if cache_dir is not None else None
        else:
            workdir_mount = PurePosixPath(str(workdir)).as_posix()
            cache_mount = PurePosixPath(str(cache_dir)).as_posix() if cache_dir is not None else None

        argv: list[str] = [self.runtime, "run"]
        if resolve_host_paths and hasattr(os, "getuid") and hasattr(os, "getgid"):
            argv.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
        if container_name:
            argv.extend(["--name", container_name])
        else:
            argv.append("--rm")

        argv.extend(
            [
                f"--network={network}",
                f"--memory={mem_mb}m",
                f"--memory-swap={mem_mb}m",
                "-v",
                f"{workdir_mount}:/workspace",
                "-w",
                "/workspace",
            ]
        )
        if cache_mount is not None:
            argv.extend(["-v", f"{cache_mount}:/nuget_cache:ro"])

        merged_env = {"MSBUILDDISABLENODEREUSE": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        if env:
            merged_env.update(env)
        for k, v in sorted(merged_env.items()):
            argv.extend(["-e", f"{k}={v}"])

        argv.extend([self.image, "bash", "-lc", command])
        return argv

    def _read_local_cgroup_metrics(
        self, container_id: str, cwd: Path
    ) -> tuple[str | None, str | None]:
        if self._cgroup_reader is not None:
            return self._cgroup_reader(container_id)

        insp = self._exec(
            [self.runtime, "inspect", "--format", "{{.Id}}", container_id],
            cwd,
            None,
            CLEANUP_COMMAND_TIMEOUT_SEC,
        )
        if insp.exit_code != 0:
            return None, None
        full_id = insp.stdout.strip()
        if not full_id:
            return None, None

        candidate_dirs = (
            Path(f"/sys/fs/cgroup/system.slice/docker-{full_id}.scope"),
            Path(f"/sys/fs/cgroup/docker/{full_id}"),
            Path(f"/sys/fs/cgroup/system.slice/libpod-{full_id}.scope"),
            Path(f"/sys/fs/cgroup/machine.slice/libpod-{full_id}.scope"),
        )
        for cgroup_dir in candidate_dirs:
            peak_file = cgroup_dir / "memory.peak"
            events_file = cgroup_dir / "memory.events"
            peak_text: str | None = None
            events_text: str | None = None
            try:
                if peak_file.is_file():
                    peak_text = peak_file.read_text(encoding="utf-8")
            except OSError:
                peak_text = None
            try:
                if events_file.is_file():
                    events_text = events_file.read_text(encoding="utf-8")
            except OSError:
                events_text = None
            if peak_text is not None or events_text is not None:
                return peak_text, events_text
        return None, None

    def _cleanup_container(
        self, container_id: str, *, timed_out: bool, cwd: Path
    ) -> tuple[bool, str]:
        stop_called = False
        stop_exit_code: int | None = None
        stop_detail = ""
        if timed_out:
            stop_called = True
            stop_res = self._exec(
                [self.runtime, "stop", "-t", str(CONTAINER_STOP_TIMEOUT_SEC), container_id],
                cwd,
                None,
                CLEANUP_COMMAND_TIMEOUT_SEC,
            )
            stop_exit_code = stop_res.exit_code
            if stop_res.exit_code != 0 and not _is_container_absent_stderr(stop_res.stderr):
                stop_detail = f"stop_exit={stop_res.exit_code}:{stop_res.stderr.strip()}"

        rm_res = self._exec(
            [self.runtime, "rm", "-f", container_id],
            cwd,
            None,
            CLEANUP_COMMAND_TIMEOUT_SEC,
        )
        rm_ok = rm_res.exit_code == 0 or _is_container_absent_stderr(rm_res.stderr)
        cleanup_ok = rm_ok and not stop_detail
        if cleanup_ok:
            detail = "stopped_and_removed" if stop_called else "removed"
        else:
            parts = []
            if stop_detail:
                parts.append(stop_detail)
            if not rm_ok:
                parts.append(f"rm_exit={rm_res.exit_code}:{rm_res.stderr.strip()}")
            detail = "; ".join(parts)

        self.cleanup_records.append(
            {
                "container_id": container_id,
                "host": self.execution_host,
                "timed_out": timed_out,
                "stop_called": stop_called,
                "stop_exit_code": stop_exit_code,
                "rm_called": True,
                "rm_exit_code": rm_res.exit_code,
                "cleanup_ok": cleanup_ok,
                "detail": detail,
            }
        )
        return cleanup_ok, detail

    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        container_id = f"swarm-p1-{uuid.uuid4().hex[:12]}"
        argv = self.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
            container_name=container_id,
        )
        raw_res: _RawExecResult | None = None
        peak_text: str | None = None
        events_text: str | None = None
        cleanup_ok = False
        cleanup_detail = ""
        try:
            raw_res = self._exec(argv, workdir, None, timeout_sec)
            if not raw_res.timed_out:
                peak_text, events_text = self._read_local_cgroup_metrics(container_id, workdir)
        finally:
            timed_out = raw_res.timed_out if raw_res is not None else True
            cleanup_ok, cleanup_detail = self._cleanup_container(
                container_id, timed_out=timed_out, cwd=workdir
            )

        assert raw_res is not None
        peak_mib, oom_kill_count = parse_cgroup_memory_metrics(peak_text, events_text)
        measurement_status = "measured_cgroup" if peak_mib is not None else "unmeasured"
        oom_killed = oom_kill_count is not None and oom_kill_count > 0
        category = classify_termination(
            exit_code=raw_res.exit_code,
            timed_out=raw_res.timed_out,
            oom_killed=oom_killed,
        )
        return CommandResult(
            exit_code=raw_res.exit_code,
            stdout=raw_res.stdout,
            stderr=raw_res.stderr,
            duration_sec=raw_res.duration_sec,
            peak_rss_mib=peak_mib,
            oom_killed=oom_killed,
            command_rendered=" ".join(shlex.quote(x) for x in argv),
            memory_measurement_status=measurement_status,
            oom_kill_count=oom_kill_count,
            termination_category=category,
            container_id=container_id,
            container_cleanup_ok=cleanup_ok,
            container_cleanup_detail=cleanup_detail,
            execution_host=self.execution_host,
        )


class RemoteSSHContainerBackend(ExecutionBackend):
    """Remote SSH container runner with path mapping, rsync transfer, cgroup accounting, and guaranteed cleanup."""

    def __init__(
        self,
        *,
        ssh_target: str = "",
        mode_name: str = ExecutionMode.MODE_B_K8_BUILD_SPLIT.value,
        runtime: str = "docker",
        image: str = "mcr.microsoft.com/dotnet/sdk:8.0",
        default_nuget_cache_dir: Path | None = None,
        default_memory_limit_gib: float = 6.0,
        execution_host: str = "",
        path_mappings: Any = None,
        remote_workdirs_root: str | None = None,
        command_executor: CommandExecutor | None = None,
        cgroup_reader: CgroupReader | None = None,
    ) -> None:
        self.mode_name = mode_name
        self.ssh_target = ssh_target.strip()
        self.execution_host = execution_host.strip() or self.ssh_target
        self.runtime = runtime
        self.default_nuget_cache_dir = default_nuget_cache_dir
        self.path_mappings: tuple[PathMapping, ...] = parse_path_mappings(path_mappings)
        self.remote_workdirs_root = (remote_workdirs_root or "").strip() or None
        self._exec: CommandExecutor = command_executor or _run_raw_argv
        self._cgroup_reader = cgroup_reader
        self.cleanup_records: list[dict[str, Any]] = []
        self._inner = LocalContainerBackend(
            mode_name=self.mode_name,
            runtime=runtime,
            image=image,
            default_nuget_cache_dir=default_nuget_cache_dir,
            default_memory_limit_gib=default_memory_limit_gib,
            execution_host=self.execution_host or "localhost",
            command_executor=self._exec,
            cgroup_reader=cgroup_reader,
        )

    def resolve_remote_path(self, local_path: Path) -> PurePosixPath:
        """Resolve a control-plane workdir path to its remote execution-node POSIX path."""
        return map_control_path_to_remote(
            local_path,
            self.path_mappings,
            remote_fallback_root=self.remote_workdirs_root,
        )

    def resolve_remote_nuget_cache_dir(
        self, nuget_cache_dir: Path | None
    ) -> PurePosixPath | None:
        """Resolve NuGet cache path on the remote execution node without assuming identical paths."""
        if nuget_cache_dir is None:
            if self.default_nuget_cache_dir is None:
                return None
            try:
                return map_control_path_to_remote(
                    self.default_nuget_cache_dir,
                    self.path_mappings,
                    remote_fallback_root=None,
                )
            except ValueError:
                return PurePosixPath(str(self.default_nuget_cache_dir))

        raw_str = PurePosixPath(str(nuget_cache_dir)).as_posix()
        try:
            return map_control_path_to_remote(
                nuget_cache_dir,
                self.path_mappings,
                remote_fallback_root=None,
            )
        except ValueError:
            pass

        if self.default_nuget_cache_dir is not None and raw_str == PurePosixPath(
            str(self.default_nuget_cache_dir)
        ).as_posix():
            return PurePosixPath(raw_str)

        for mapping in self.path_mappings:
            rem = mapping.remote_prefix.rstrip("/")
            if raw_str == rem or raw_str.startswith(rem + "/"):
                return PurePosixPath(raw_str)

        if self.default_nuget_cache_dir is not None:
            return PurePosixPath(str(self.default_nuget_cache_dir))

        raise ValueError(
            f"No remote path mapping configured for nuget_cache_dir: {nuget_cache_dir}"
        )

    def build_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
        container_name: str | None = None,
    ) -> list[str]:
        if not self.ssh_target:
            return self._inner.build_command(
                workdir=workdir,
                command=command,
                env=env,
                memory_limit_gib=memory_limit_gib,
                network=network,
                nuget_cache_dir=nuget_cache_dir,
                container_name=container_name,
            )

        remote_workdir = self.resolve_remote_path(workdir)
        remote_cache = self.resolve_remote_nuget_cache_dir(nuget_cache_dir)
        inner_argv = self._inner.build_command(
            workdir=Path(remote_workdir.as_posix()),
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=Path(remote_cache.as_posix()) if remote_cache is not None else None,
            container_name=container_name,
            resolve_host_paths=False,
        )
        remote_cmd = " ".join(shlex.quote(tok) for tok in inner_argv)
        return ["ssh", "-o", "BatchMode=yes", self.ssh_target, remote_cmd]

    def _build_sync_to_remote_commands(
        self, local_workdir: Path, remote_workdir: PurePosixPath
    ) -> tuple[list[str], list[str]]:
        local_src = Path(local_workdir).resolve().as_posix().rstrip("/") + "/"
        remote_dst = f"{self.ssh_target}:{remote_workdir.as_posix().rstrip('/')}/"
        mkdir_argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            self.ssh_target,
            f"mkdir -p {shlex.quote(remote_workdir.as_posix())}",
        ]
        rsync_argv = [
            "rsync",
            "-az",
            "--delete",
            "-e",
            "ssh -o BatchMode=yes",
            local_src,
            remote_dst,
        ]
        return mkdir_argv, rsync_argv

    def _build_sync_from_remote_command(
        self, remote_workdir: PurePosixPath, local_workdir: Path
    ) -> list[str]:
        remote_src = f"{self.ssh_target}:{remote_workdir.as_posix().rstrip('/')}/"
        local_dst = Path(local_workdir).resolve().as_posix().rstrip("/") + "/"
        return [
            "rsync",
            "-az",
            "--delete",
            "-e",
            "ssh -o BatchMode=yes",
            remote_src,
            local_dst,
        ]

    def _read_remote_cgroup_metrics(
        self, container_id: str, cwd: Path
    ) -> tuple[str | None, str | None]:
        if self._cgroup_reader is not None:
            return self._cgroup_reader(container_id)

        quoted_rt = shlex.quote(self.runtime)
        quoted_cid = shlex.quote(container_id)
        probe_script = (
            f"cid=$({quoted_rt} inspect --format '{{{{.Id}}}}' {quoted_cid} 2>/dev/null || true); "
            "if [ -n \"$cid\" ]; then "
            "for d in "
            "\"/sys/fs/cgroup/system.slice/docker-${cid}.scope\" "
            "\"/sys/fs/cgroup/docker/${cid}\" "
            "\"/sys/fs/cgroup/system.slice/libpod-${cid}.scope\" "
            "\"/sys/fs/cgroup/machine.slice/libpod-${cid}.scope\"; do "
            "if [ -d \"$d\" ]; then "
            "if [ -r \"$d/memory.peak\" ]; then echo \"__PEAK__=$(cat \"$d/memory.peak\")\"; fi; "
            "if [ -r \"$d/memory.events\" ]; then echo \"__EVENTS_START__\"; cat \"$d/memory.events\"; echo \"__EVENTS_END__\"; fi; "
            "break; fi; done; fi"
        )
        res = self._exec(
            ["ssh", "-o", "BatchMode=yes", self.ssh_target, probe_script],
            cwd,
            None,
            CLEANUP_COMMAND_TIMEOUT_SEC,
        )
        if res.exit_code != 0:
            return None, None

        peak_text: str | None = None
        events_lines: list[str] = []
        in_events = False
        for line in res.stdout.splitlines():
            if line.startswith("__PEAK__="):
                peak_text = line[len("__PEAK__=") :].strip()
            elif line.strip() == "__EVENTS_START__":
                in_events = True
            elif line.strip() == "__EVENTS_END__":
                in_events = False
            elif in_events:
                events_lines.append(line)

        events_text = "\n".join(events_lines) if events_lines else None
        return peak_text, events_text

    def _cleanup_remote_container(
        self, container_id: str, *, timed_out: bool, cwd: Path
    ) -> tuple[bool, str]:
        stop_called = False
        stop_exit_code: int | None = None
        stop_detail = ""
        if timed_out:
            stop_called = True
            stop_cmd = " ".join(
                shlex.quote(tok)
                for tok in (self.runtime, "stop", "-t", str(CONTAINER_STOP_TIMEOUT_SEC), container_id)
            )
            stop_res = self._exec(
                ["ssh", "-o", "BatchMode=yes", self.ssh_target, stop_cmd],
                cwd,
                None,
                CLEANUP_COMMAND_TIMEOUT_SEC,
            )
            stop_exit_code = stop_res.exit_code
            if stop_res.exit_code != 0 and not _is_container_absent_stderr(stop_res.stderr):
                stop_detail = f"stop_exit={stop_res.exit_code}:{stop_res.stderr.strip()}"

        rm_cmd = " ".join(shlex.quote(tok) for tok in (self.runtime, "rm", "-f", container_id))
        rm_res = self._exec(
            ["ssh", "-o", "BatchMode=yes", self.ssh_target, rm_cmd],
            cwd,
            None,
            CLEANUP_COMMAND_TIMEOUT_SEC,
        )
        rm_ok = rm_res.exit_code == 0 or _is_container_absent_stderr(rm_res.stderr)
        cleanup_ok = rm_ok and not stop_detail
        if cleanup_ok:
            detail = "stopped_and_removed" if stop_called else "removed"
        else:
            parts = []
            if stop_detail:
                parts.append(stop_detail)
            if not rm_ok:
                parts.append(f"rm_exit={rm_res.exit_code}:{rm_res.stderr.strip()}")
            detail = "; ".join(parts)

        self.cleanup_records.append(
            {
                "container_id": container_id,
                "host": self.execution_host,
                "ssh_target": self.ssh_target,
                "timed_out": timed_out,
                "stop_called": stop_called,
                "stop_exit_code": stop_exit_code,
                "rm_called": True,
                "rm_exit_code": rm_res.exit_code,
                "cleanup_ok": cleanup_ok,
                "detail": detail,
            }
        )
        return cleanup_ok, detail

    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        if not self.ssh_target:
            return self._inner.run_command(
                workdir=workdir,
                command=command,
                env=env,
                timeout_sec=timeout_sec,
                memory_limit_gib=memory_limit_gib,
                network=network,
                nuget_cache_dir=nuget_cache_dir,
            )

        remote_workdir = self.resolve_remote_path(workdir)
        mkdir_argv, push_argv = self._build_sync_to_remote_commands(workdir, remote_workdir)
        sync_timeout = (
            min(timeout_sec, SYNC_COMMAND_TIMEOUT_SEC)
            if timeout_sec is not None
            else SYNC_COMMAND_TIMEOUT_SEC
        )

        mkdir_res = self._exec(mkdir_argv, workdir, None, sync_timeout)
        if mkdir_res.exit_code != 0:
            return CommandResult(
                exit_code=mkdir_res.exit_code,
                stdout=mkdir_res.stdout,
                stderr=f"Failed to prepare remote workdir {remote_workdir}: {mkdir_res.stderr}",
                duration_sec=mkdir_res.duration_sec,
                peak_rss_mib=None,
                oom_killed=False,
                command_rendered=" ".join(shlex.quote(x) for x in mkdir_argv),
                memory_measurement_status="unmeasured",
                termination_category="timeout" if mkdir_res.timed_out else "transfer_failed",
                execution_host=self.execution_host,
            )

        push_res = self._exec(push_argv, workdir, None, sync_timeout)
        if push_res.exit_code != 0:
            return CommandResult(
                exit_code=push_res.exit_code,
                stdout=push_res.stdout,
                stderr=f"Failed to transfer workdir to {self.ssh_target}:{remote_workdir}: {push_res.stderr}",
                duration_sec=round(mkdir_res.duration_sec + push_res.duration_sec, 4),
                peak_rss_mib=None,
                oom_killed=False,
                command_rendered=" ".join(shlex.quote(x) for x in push_argv),
                memory_measurement_status="unmeasured",
                termination_category="timeout" if push_res.timed_out else "transfer_failed",
                execution_host=self.execution_host,
            )

        container_id = f"swarm-p1-{uuid.uuid4().hex[:12]}"
        argv = self.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
            container_name=container_id,
        )
        raw_res: _RawExecResult | None = None
        peak_text: str | None = None
        events_text: str | None = None
        cleanup_ok = False
        cleanup_detail = ""
        pull_res: _RawExecResult | None = None
        try:
            raw_res = self._exec(argv, workdir, None, timeout_sec)
            if not raw_res.timed_out:
                peak_text, events_text = self._read_remote_cgroup_metrics(container_id, workdir)
        finally:
            timed_out = raw_res.timed_out if raw_res is not None else True
            cleanup_ok, cleanup_detail = self._cleanup_remote_container(
                container_id, timed_out=timed_out, cwd=workdir
            )
            pull_argv = self._build_sync_from_remote_command(remote_workdir, workdir)
            pull_res = self._exec(pull_argv, workdir, None, SYNC_COMMAND_TIMEOUT_SEC)

        assert raw_res is not None
        peak_mib, oom_kill_count = parse_cgroup_memory_metrics(peak_text, events_text)
        measurement_status = "measured_cgroup" if peak_mib is not None else "unmeasured"
        oom_killed = oom_kill_count is not None and oom_kill_count > 0
        exit_code = raw_res.exit_code
        stderr = raw_res.stderr
        category = classify_termination(
            exit_code=exit_code,
            timed_out=raw_res.timed_out,
            oom_killed=oom_killed,
        )
        if pull_res is not None and pull_res.exit_code != 0:
            pull_note = f"Failed to retrieve workdir from {self.ssh_target}:{remote_workdir}: {pull_res.stderr}"
            stderr = f"{stderr}\n{pull_note}".strip()
            if exit_code == 0:
                exit_code = pull_res.exit_code
                category = "transfer_failed"

        return CommandResult(
            exit_code=exit_code,
            stdout=raw_res.stdout,
            stderr=stderr,
            duration_sec=raw_res.duration_sec,
            peak_rss_mib=peak_mib,
            oom_killed=oom_killed,
            command_rendered=" ".join(shlex.quote(x) for x in argv),
            memory_measurement_status=measurement_status,
            oom_kill_count=oom_kill_count,
            termination_category=category,
            container_id=container_id,
            container_cleanup_ok=cleanup_ok,
            container_cleanup_detail=cleanup_detail,
            execution_host=self.execution_host,
        )


class LocalSubprocessBackend(ExecutionBackend):
    """Direct subprocess backend for Agy offline unit/integration testing without Docker."""

    def __init__(
        self,
        *,
        mode_name: str = ExecutionMode.MODE_A_EVO.value,
        simulated_oom_command_substring: str | None = None,
    ) -> None:
        self.mode_name = mode_name
        self.simulated_oom_command_substring = simulated_oom_command_substring

    def build_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> list[str]:
        return ["bash", "-lc", command]

    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        if (
            self.simulated_oom_command_substring
            and self.simulated_oom_command_substring in command
        ):
            return CommandResult(
                exit_code=137,
                stdout="",
                stderr="Killed (simulated cgroup oom_kill=1 exit 137)\n",
                duration_sec=0.05,
                peak_rss_mib=(memory_limit_gib or 6.0) * 1024.0,
                oom_killed=True,
                command_rendered=command,
                memory_measurement_status="simulated_cgroup",
                oom_kill_count=1,
                termination_category="oom_killed",
                execution_host="localhost",
            )
        argv = self.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )
        run_env = os.environ.copy()
        if env:
            run_env.update(env)
        return _execute_argv(argv, cwd=workdir, env=run_env, timeout_sec=timeout_sec)


def _execute_argv(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout_sec: float | None = None,
) -> CommandResult:
    raw = _run_raw_argv(argv, cwd=cwd, env=env, timeout_sec=timeout_sec)
    # Without container cgroup telemetry, memory peak is unmeasured (never substitute client RSS)
    # and exit 137 without cgroup oom_kill evidence is never classified as OOM.
    category = classify_termination(
        exit_code=raw.exit_code,
        timed_out=raw.timed_out,
        oom_killed=False,
    )
    return CommandResult(
        exit_code=raw.exit_code,
        stdout=raw.stdout,
        stderr=raw.stderr,
        duration_sec=raw.duration_sec,
        peak_rss_mib=None,
        oom_killed=False,
        command_rendered=" ".join(shlex.quote(x) for x in argv),
        memory_measurement_status="unmeasured",
        oom_kill_count=None,
        termination_category=category,
        execution_host="localhost",
    )


def create_execution_backend(
    mode: ExecutionMode,
    node_paths: dict[str, Any],
    budgets: BudgetsConfig,
) -> ExecutionBackend:
    """Factory selecting local vs remote SSH execution strictly from node_paths host config."""
    if mode == ExecutionMode.MODE_A_EVO:
        cfg = node_paths.get("compute_plane_mode_a", {})
    elif mode == ExecutionMode.MODE_B_K8_BUILD_SPLIT:
        cfg = node_paths.get("compute_plane_mode_b", {})
    else:
        raise ValueError(f"Unsupported execution mode: {mode}")

    control_host = str((node_paths.get("control_plane") or {}).get("host") or "").strip()
    compute_host = str(cfg.get("host") or "").strip()
    ssh_target = str(cfg.get("ssh_target") or "").strip()
    runtime = str(cfg.get("container_runtime", "docker"))
    image = str(cfg.get("dotnet_image", "mcr.microsoft.com/dotnet/sdk:8.0"))
    nuget = cfg.get("nuget_cache_dir")
    nuget_path = Path(nuget) if nuget else None

    if ssh_target:
        effective_ssh_target = ssh_target
        is_remote = True
    elif (
        compute_host
        and compute_host.lower() not in LOCAL_HOST_ALIASES
        and compute_host != control_host
    ):
        effective_ssh_target = compute_host
        is_remote = True
    else:
        effective_ssh_target = ""
        is_remote = False

    if is_remote:
        return RemoteSSHContainerBackend(
            ssh_target=effective_ssh_target,
            mode_name=mode.value,
            runtime=runtime,
            image=image,
            default_nuget_cache_dir=nuget_path,
            default_memory_limit_gib=budgets.container_memory_limit_gib,
            execution_host=compute_host or effective_ssh_target,
            path_mappings=cfg.get("path_mappings"),
            remote_workdirs_root=str(cfg.get("workdirs_root") or "").strip() or None,
        )

    return LocalContainerBackend(
        mode_name=mode.value,
        runtime=runtime,
        image=image,
        default_nuget_cache_dir=nuget_path,
        default_memory_limit_gib=budgets.container_memory_limit_gib,
        execution_host=compute_host or control_host or "localhost",
    )
