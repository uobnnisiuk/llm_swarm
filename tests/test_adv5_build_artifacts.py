"""SWARM-ADV-5 regression tests for declared Gate 1 build artifact directories.

Covers:
- Test A: Real CAL-01 / CAL-02 profiles with a minimal Footprint-layout repo and fake dotnet
          pass Gate 1 and record newly created bin/ and obj/ paths in build_artifact_paths.
- Test B: New files written outside declared build_artifact_dirs still fail with exit 11.
- Test C: Modifying a tracked file during Gate 1 still fails with exit 11.
- Test D: Modifying a tracked file inside bin/ (present in pre_state) still fails with exit 11.
- Test E: Deleting a tracked file during Gate 1 still fails with exit 11.
- Edge cases: File literally named 'bin', mixed artifact + mismatch recording, and
              fail-closed validation of invalid build_artifact_dirs.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import WORKDIR_MISMATCH_EXIT_CODE, Gate1Runner
from scripts.snapshot_builder import build_stripped_tarball, materialize_isolated_workspace

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
CAL01_PROFILE = REPO_ROOT / "config" / "gate1_profiles" / "CAL-01.yaml"
CAL02_PROFILE = REPO_ROOT / "config" / "gate1_profiles" / "CAL-02.yaml"


def _init_footprint_repo(
    path: Path,
    *,
    include_tracked_bin_file: bool = False,
    gitignore_content: str = "bin/\nobj/\nresults/\n",
) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".gitignore").write_text(gitignore_content, encoding="utf-8")
    (path / "FootprintSim.sln").write_text(
        "Microsoft Visual Studio Solution File, Format Version 12.00\n",
        encoding="utf-8",
    )

    cli_dir = path / "src" / "FootprintSim.Cli"
    cli_dir.mkdir(parents=True)
    (cli_dir / "FootprintSim.Cli.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk" />\n',
        encoding="utf-8",
    )
    (cli_dir / "Program.cs").write_text('Console.WriteLine("v1");\n', encoding="utf-8")
    (path / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")

    tests_dir = path / "tests" / "FootprintSim.Tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "FootprintSim.Tests.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk" />\n',
        encoding="utf-8",
    )

    gh_scripts = path / ".github" / "scripts"
    gh_scripts.mkdir(parents=True)
    (gh_scripts / "test_smoke.py").write_text(
        "import unittest\n\n\n"
        "class TestSmoke(unittest.TestCase):\n"
        "    def test_ok(self) -> None:\n"
        "        self.assertEqual(1 + 1, 2)\n",
        encoding="utf-8",
    )

    scripts_dir = path / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "check-environment.sh").write_text(
        "#!/usr/bin/env bash\nexit 0\n",
        encoding="utf-8",
    )

    if include_tracked_bin_file:
        tracked_bin = path / "src" / "proj" / "bin" / "keep.txt"
        tracked_bin.parent.mkdir(parents=True, exist_ok=True)
        tracked_bin.write_text("original\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "tester"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True)


def _write_fake_dotnet(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_dotnet = bin_dir / "dotnet"
    fake_dotnet.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "subcmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "cwd = Path.cwd()\n"
        "csprojs = sorted(cwd.rglob('*.csproj'))\n\n"
        "if subcmd == 'restore':\n"
        "    for csproj in csprojs:\n"
        "        obj_dir = csproj.parent / 'obj'\n"
        "        obj_dir.mkdir(parents=True, exist_ok=True)\n"
        "        (obj_dir / 'project.assets.json').write_text('{\"version\": 3}\\n', encoding='utf-8')\n"
        "elif subcmd == 'build':\n"
        "    for csproj in csprojs:\n"
        "        proj_name = csproj.stem\n"
        "        out_bin = csproj.parent / 'bin' / 'Release' / 'net8.0'\n"
        "        out_bin.mkdir(parents=True, exist_ok=True)\n"
        "        (out_bin / f'{proj_name}.dll').write_bytes(b'FAKE_DLL')\n"
        "        out_obj = csproj.parent / 'obj' / 'Release' / 'net8.0'\n"
        "        out_obj.mkdir(parents=True, exist_ok=True)\n"
        "        (out_obj / f'{proj_name}.dll').write_bytes(b'FAKE_OBJ_DLL')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    os.chmod(fake_dotnet, 0o755)
    return fake_dotnet


class TestAdv5BuildArtifacts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source_repo = self.base / "source_repo"
        _init_footprint_repo(self.source_repo)
        self.snapshots_dir = self.base / "snapshots"
        self.tar_path = build_stripped_tarball(
            self.source_repo, "HEAD", self.snapshots_dir / "ADV5-01.tar"
        )
        self.fake_bin = self.base / "fake_bin"
        _write_fake_dotnet(self.fake_bin)
        self.runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_profile(
        self,
        filename: str,
        command: str,
        *,
        build_artifact_dirs: object = ("bin", "obj"),
    ) -> Path:
        data: dict[str, object] = {
            "task_id": "ADV5-01",
            "environment": {},
            "container_options": {"network": "none", "memory_limit_gib": 6.0},
            "steps": [{"name": "Run step", "command": command}],
        }
        if build_artifact_dirs is not None:
            data["build_artifact_dirs"] = (
                list(build_artifact_dirs)
                if isinstance(build_artifact_dirs, tuple)
                else build_artifact_dirs
            )
        profile_path = self.base / filename
        profile_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return profile_path

    def test_a_real_profiles_allow_declared_bin_obj_build_artifacts(self) -> None:
        patched_path = f"{self.fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        for label, profile_path in (("CAL-01", CAL01_PROFILE), ("CAL-02", CAL02_PROFILE)):
            with self.subTest(profile=label):
                ws = self.base / f"ws_{label}"
                base_sha = materialize_isolated_workspace(self.tar_path, ws)
                (ws / "src" / "FootprintSim.Cli" / "Program.cs").write_text(
                    'Console.WriteLine("v2");\n',
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"PATH": patched_path}):
                    res = self.runner.run(ws, profile_path, base_sha=base_sha)

                self.assertTrue(res.passed, msg=res.error_summary)
                self.assertEqual(res.exit_code, 0)
                self.assertEqual(len(res.step_logs), 9)
                self.assertEqual(res.build_artifact_paths, sorted(res.build_artifact_paths))
                self.assertIn(
                    "src/FootprintSim.Cli/obj/project.assets.json",
                    res.build_artifact_paths,
                )
                self.assertIn(
                    "src/FootprintSim.Cli/bin/Release/net8.0/FootprintSim.Cli.dll",
                    res.build_artifact_paths,
                )
                self.assertIn(
                    "tests/FootprintSim.Tests/obj/project.assets.json",
                    res.build_artifact_paths,
                )
                self.assertIn(
                    "tests/FootprintSim.Tests/bin/Release/net8.0/FootprintSim.Tests.dll",
                    res.build_artifact_paths,
                )

    def test_b_new_file_outside_declared_artifact_dirs_fails(self) -> None:
        profile = self._write_profile(
            "profile_b.yaml",
            "mkdir -p src/gen && echo x > src/gen/Generated.cs",
        )
        ws = self.base / "ws_b"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertEqual(res.failed_step, "workdir_consistency_check")
        self.assertIn("WORKDIR_STATE_MISMATCH", res.error_summary)
        self.assertIn("src/gen/Generated.cs", res.error_summary)

    def test_c_modifying_tracked_file_fails_even_with_declared_artifact_dirs(self) -> None:
        profile = self._write_profile(
            "profile_c.yaml",
            "echo tampered > src/Solver.cs",
        )
        ws = self.base / "ws_c"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertEqual(res.failed_step, "workdir_consistency_check")
        self.assertIn("WORKDIR_STATE_MISMATCH", res.error_summary)
        self.assertIn("src/Solver.cs", res.error_summary)

    def test_d_modifying_tracked_file_inside_bin_fails(self) -> None:
        repo_d = self.base / "source_repo_d"
        _init_footprint_repo(
            repo_d,
            include_tracked_bin_file=True,
            gitignore_content="obj/\nresults/\n",
        )
        tar_d = build_stripped_tarball(repo_d, "HEAD", self.snapshots_dir / "ADV5-D.tar")

        profile = self._write_profile(
            "profile_d.yaml",
            "echo tampered > src/proj/bin/keep.txt",
        )
        ws = self.base / "ws_d"
        base_sha = materialize_isolated_workspace(tar_d, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertEqual(res.failed_step, "workdir_consistency_check")
        self.assertIn("WORKDIR_STATE_MISMATCH", res.error_summary)
        self.assertIn("src/proj/bin/keep.txt", res.error_summary)
        self.assertNotIn("src/proj/bin/keep.txt", res.build_artifact_paths)

    def test_e_deleting_tracked_file_fails_even_with_declared_artifact_dirs(self) -> None:
        profile = self._write_profile(
            "profile_e.yaml",
            "rm src/Solver.cs",
        )
        ws = self.base / "ws_e"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "FootprintSim.Cli" / "Program.cs").write_text(
            'Console.WriteLine("v2");\n',
            encoding="utf-8",
        )

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertEqual(res.failed_step, "workdir_consistency_check")
        self.assertIn("WORKDIR_STATE_MISMATCH", res.error_summary)
        self.assertIn("src/Solver.cs", res.error_summary)

    def test_file_named_bin_is_not_excluded_as_build_artifact(self) -> None:
        profile = self._write_profile(
            "profile_file_named_bin.yaml",
            "echo not_a_dir > src/bin",
        )
        ws = self.base / "ws_file_named_bin"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertIn("src/bin", res.error_summary)
        self.assertNotIn("src/bin", res.build_artifact_paths)

    def test_mismatch_failure_still_records_build_artifact_paths(self) -> None:
        profile = self._write_profile(
            "profile_mixed.yaml",
            "mkdir -p src/proj/bin src/gen && echo a > src/proj/bin/app.dll && echo b > src/gen/Out.cs",
        )
        ws = self.base / "ws_mixed"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        res = self.runner.run(ws, profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertIn("src/gen/Out.cs", res.error_summary)
        self.assertIn("src/proj/bin/app.dll", res.build_artifact_paths)

    def test_invalid_build_artifact_dirs_fails_closed(self) -> None:
        invalid_cases: list[tuple[str, object]] = [
            ("string_not_list", "bin"),
            ("empty_element", [""]),
            ("slash_element", ["src/bin"]),
            ("backslash_element", ["src\\bin"]),
            ("non_string_element", [123]),
            ("parent_ref", [".."]),
        ]
        ws = self.base / "ws_invalid_cfg"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")

        for name, bad_value in invalid_cases:
            with self.subTest(case=name):
                profile = self._write_profile(
                    f"profile_invalid_{name}.yaml",
                    "true",
                    build_artifact_dirs=bad_value,
                )
                res = self.runner.run(ws, profile, base_sha=base_sha)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, 2)
                self.assertEqual(res.failed_step, "profile_validation")
                self.assertIn("[GATE1_FAIL:INVALID_BUILD_ARTIFACT_DIRS]", res.error_summary)


if __name__ == "__main__":
    unittest.main()
