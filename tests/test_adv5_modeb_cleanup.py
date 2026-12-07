"""SWARM-ADV-5 residual tests: Mode B local container --user and clean-tree cleanup failure classification."""

from __future__ import annotations

import errno
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from orchestrator.execution_backend import (
    LocalContainerBackend,
    LocalSubprocessBackend,
    RemoteSSHContainerBackend,
)
from orchestrator.gate1_runner import Gate1Runner, compute_error_hash
from scripts.snapshot_builder import build_stripped_tarball, materialize_isolated_workspace

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _init_minimal_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".gitignore").write_text("bin/\nobj/\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "Solver.cs").write_text("public class Solver { public int X = 1; }\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "tester"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True)


class TestAdv5ModeBCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source_repo = self.base / "source_repo"
        _init_minimal_repo(self.source_repo)
        self.tar_path = build_stripped_tarball(
            self.source_repo, "HEAD", self.base / "snapshots" / "ADV5-MODEB.tar"
        )
        self.profile_path = self.base / "mock_ci.yaml"
        self.profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": "ADV5-MODEB",
                    "environment": {"MOCK_ENV": "1"},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {"name": "Step 1 echo", "command": "echo step1-ok"},
                        {"name": "Step 2 check src", "command": "test -f src/Solver.cs"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_local_build_command_includes_user_uid_gid_immediately_after_run(self) -> None:
        backend = LocalContainerBackend(runtime="docker", image="mcr.microsoft.com/dotnet/sdk:8.0")
        argv = backend.build_command(
            workdir=self.base,
            command="dotnet build",
            resolve_host_paths=True,
        )
        self.assertEqual(argv[0], "docker")
        self.assertEqual(argv[1], "run")
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            expected_user = f"{os.getuid()}:{os.getgid()}"
            self.assertEqual(argv[2:4], ["--user", expected_user])
            self.assertEqual(argv[4], "--rm")

        argv_named = backend.build_command(
            workdir=self.base,
            command="dotnet build",
            container_name="swarm-test-ctr",
            resolve_host_paths=True,
        )
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            expected_user = f"{os.getuid()}:{os.getgid()}"
            self.assertEqual(argv_named[2:4], ["--user", expected_user])
            self.assertEqual(argv_named[4:6], ["--name", "swarm-test-ctr"])

        # RemoteSSHContainerBackend with empty ssh_target delegates locally and includes --user
        local_fallback = RemoteSSHContainerBackend(ssh_target="")
        fallback_argv = local_fallback.build_command(workdir=self.base, command="dotnet build")
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            self.assertEqual(fallback_argv[2:4], ["--user", f"{os.getuid()}:{os.getgid()}"])

    def test_remote_build_command_omits_user_flag(self) -> None:
        backend = LocalContainerBackend(runtime="docker", image="mcr.microsoft.com/dotnet/sdk:8.0")
        argv = backend.build_command(
            workdir=Path("/remote/workdirs/run-1"),
            command="dotnet build",
            resolve_host_paths=False,
        )
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertNotIn("--user", argv)

        remote_backend = RemoteSSHContainerBackend(
            ssh_target="evo-x3",
            remote_workdirs_root="/remote/workdirs",
        )
        ssh_argv = remote_backend.build_command(workdir=self.base, command="dotnet build")
        self.assertEqual(ssh_argv[0], "ssh")
        self.assertNotIn("--user", ssh_argv[-1])

    def test_clean_tree_cleanup_permission_error_is_classified_not_raised(self) -> None:
        ws = self.base / "ws_cleanup_fail"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text(
            "public class Solver { public int X = 2; }\n",
            encoding="utf-8",
        )

        orig_cleanup = tempfile.TemporaryDirectory.cleanup

        def _failing_cleanup(td_self: tempfile.TemporaryDirectory[str]) -> None:
            td_name = td_self.name
            orig_cleanup(td_self)
            if "swarm_gate1_clean_" in td_name:
                raise PermissionError(
                    errno.EACCES,
                    "Permission denied",
                    f"{td_name}/repo/src/bin/Release/net8.0/app.dll",
                )

        with mock.patch.object(tempfile.TemporaryDirectory, "cleanup", _failing_cleanup):
            res = self.runner.run(ws, self.profile_path, base_sha=base_sha)

        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(res.failed_step, "clean_tree_cleanup")
        self.assertEqual(res.termination_category, "non_zero_exit")
        self.assertEqual(res.duration_sec, 0.0)
        self.assertIsNone(res.peak_rss_mib)
        self.assertTrue(
            res.error_summary.startswith("[GATE1_FAIL:CLEAN_TREE_CLEANUP_FAILED] "),
            msg=res.error_summary,
        )
        self.assertIn("swarm_gate1_clean_", res.error_summary)
        self.assertIn("operational failure", res.error_summary)
        self.assertEqual(
            res.error_hash,
            compute_error_hash("clean_tree_cleanup", 2, res.error_summary, ""),
        )

    def test_unrelated_oserror_propagates_without_being_caught(self) -> None:
        ws = self.base / "ws_unrelated_oserror"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text(
            "public class Solver { public int X = 3; }\n",
            encoding="utf-8",
        )

        orig_cleanup = tempfile.TemporaryDirectory.cleanup

        def _unrelated_cleanup_error(td_self: tempfile.TemporaryDirectory[str]) -> None:
            td_name = td_self.name
            orig_cleanup(td_self)
            if "swarm_gate1_clean_" in td_name:
                raise PermissionError(
                    errno.EACCES,
                    "Permission denied",
                    "/tmp/unrelated_directory/some_file.bin",
                )

        with mock.patch.object(tempfile.TemporaryDirectory, "cleanup", _unrelated_cleanup_error):
            with self.assertRaises(PermissionError):
                self.runner.run(ws, self.profile_path, base_sha=base_sha)

        # Also verify an unrelated OSError during backend execution propagates unchanged
        with mock.patch.object(
            self.runner.backend,
            "run_command",
            side_effect=OSError(errno.EIO, "Input/output error", "/var/tmp/unrelated_disk"),
        ):
            with self.assertRaises(OSError):
                self.runner.run(ws, self.profile_path, base_sha=base_sha)


if __name__ == "__main__":
    unittest.main()
