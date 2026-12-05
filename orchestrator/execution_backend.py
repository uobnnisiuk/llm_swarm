"""ExecutionBackend abstraction for Mode A (EVO-X3) and Mode B (K8 Plus build split).

Reference: DESIGN.md Section 2, IMPLEMENTATION_PLAN.md Step 2, ACCEPTANCE_TESTS.md AT-07, AT-08.
"""

from __future__ import annotations

import abc
import os
import resource
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestrator.models import BudgetsConfig, ExecutionMode


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    peak_rss_mib: float
    oom_killed: bool
    command_rendered: str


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
        """Execute a command in the isolated environment and capture timing/RSS/OOM status."""


class LocalContainerBackend(ExecutionBackend):
    """Mode A (EVO-X3) or local Docker/Podman container runner with strict isolation."""

    def __init__(
        self,
        *,
        mode_name: str = ExecutionMode.MODE_A_EVO.value,
        runtime: str = "docker",
        image: str = "mcr.microsoft.com/dotnet/sdk:8.0",
        default_nuget_cache_dir: Path | None = None,
        default_memory_limit_gib: float = 6.0,
    ) -> None:
        self.mode_name = mode_name
        self.runtime = runtime
        self.image = image
        self.default_nuget_cache_dir = default_nuget_cache_dir
        self.default_memory_limit_gib = default_memory_limit_gib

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
        mem_gib = memory_limit_gib if memory_limit_gib is not None else self.default_memory_limit_gib
        mem_mb = max(64, int(round(mem_gib * 1024)))
        cache_dir = nuget_cache_dir or self.default_nuget_cache_dir

        argv: list[str] = [
            self.runtime,
            "run",
            "--rm",
            f"--network={network}",
            f"--memory={mem_mb}m",
            f"--memory-swap={mem_mb}m",
            "-v",
            f"{Path(workdir).resolve()}:/workspace",
            "-w",
            "/workspace",
        ]
        if cache_dir is not None:
            argv.extend(["-v", f"{Path(cache_dir).resolve()}:/nuget_cache:ro"])

        merged_env = {"MSBUILDDISABLENODEREUSE": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        if env:
            merged_env.update(env)
        for k, v in sorted(merged_env.items()):
            argv.extend(["-e", f"{k}={v}"])

        # Wrap inside /usr/bin/time if available or plain bash -lc for portability
        argv.extend([self.image, "bash", "-lc", command])
        return argv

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
        argv = self.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )
        return _execute_argv(argv, cwd=workdir, timeout_sec=timeout_sec)


class RemoteSSHContainerBackend(ExecutionBackend):
    """Mode B (K8 Plus build split): runs isolated container locally on K8 or over SSH."""

    def __init__(
        self,
        *,
        ssh_target: str = "",
        runtime: str = "docker",
        image: str = "mcr.microsoft.com/dotnet/sdk:8.0",
        default_nuget_cache_dir: Path | None = None,
        default_memory_limit_gib: float = 6.0,
    ) -> None:
        self.mode_name = ExecutionMode.MODE_B_K8_BUILD_SPLIT.value
        self.ssh_target = ssh_target.strip()
        self._inner = LocalContainerBackend(
            mode_name=self.mode_name,
            runtime=runtime,
            image=image,
            default_nuget_cache_dir=default_nuget_cache_dir,
            default_memory_limit_gib=default_memory_limit_gib,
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
    ) -> list[str]:
        inner_argv = self._inner.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )
        if not self.ssh_target:
            return inner_argv
        remote_cmd = " ".join(shlex.quote(tok) for tok in inner_argv)
        return ["ssh", "-o", "BatchMode=yes", self.ssh_target, remote_cmd]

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
        argv = self.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )
        return _execute_argv(argv, cwd=workdir, timeout_sec=timeout_sec)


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
                stderr="Killed (simulated OOMKill exit 137)\n",
                duration_sec=0.05,
                peak_rss_mib=(memory_limit_gib or 6.0) * 1024.0,
                oom_killed=True,
                command_rendered=command,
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
    start = time.monotonic()
    rusage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        exit_code = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - start
        return CommandResult(
            exit_code=124,
            stdout=exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
            stderr=f"Command timed out after {timeout_sec}s",
            duration_sec=elapsed,
            peak_rss_mib=0.0,
            oom_killed=False,
            command_rendered=" ".join(shlex.quote(x) for x in argv),
        )
    elapsed = time.monotonic() - start
    rusage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
    # On Linux ru_maxrss is in KiB
    peak_kib = max(rusage_before.ru_maxrss, rusage_after.ru_maxrss)
    peak_rss_mib = round(peak_kib / 1024.0, 2)
    oom_killed = (exit_code == 137) or ("oom" in stderr.lower() and exit_code != 0)
    return CommandResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_sec=round(elapsed, 4),
        peak_rss_mib=peak_rss_mib,
        oom_killed=oom_killed,
        command_rendered=" ".join(shlex.quote(x) for x in argv),
    )


def create_execution_backend(
    mode: ExecutionMode,
    node_paths: dict[str, Any],
    budgets: BudgetsConfig,
) -> ExecutionBackend:
    """Factory switching cleanly between Mode A (EVO) and Mode B (K8 split) via config only."""
    if mode == ExecutionMode.MODE_A_EVO:
        cfg = node_paths.get("compute_plane_mode_a", {})
        nuget = cfg.get("nuget_cache_dir")
        return LocalContainerBackend(
            mode_name=ExecutionMode.MODE_A_EVO.value,
            runtime=str(cfg.get("container_runtime", "docker")),
            image=str(cfg.get("dotnet_image", "mcr.microsoft.com/dotnet/sdk:8.0")),
            default_nuget_cache_dir=Path(nuget) if nuget else None,
            default_memory_limit_gib=budgets.container_memory_limit_gib,
        )
    if mode == ExecutionMode.MODE_B_K8_BUILD_SPLIT:
        cfg = node_paths.get("compute_plane_mode_b", {})
        nuget = cfg.get("nuget_cache_dir")
        return RemoteSSHContainerBackend(
            ssh_target=str(cfg.get("ssh_target", "")),
            runtime=str(cfg.get("container_runtime", "docker")),
            image=str(cfg.get("dotnet_image", "mcr.microsoft.com/dotnet/sdk:8.0")),
            default_nuget_cache_dir=Path(nuget) if nuget else None,
            default_memory_limit_gib=budgets.container_memory_limit_gib,
        )
    raise ValueError(f"Unsupported execution mode: {mode}")
