"""SWARM-ADV-6 regression tests: .NET toolchain config files must be blocked by protected path checks.

Verifies both Python (`check_protected_paths`) and shell (`scripts/check_protected_paths.sh`)
reject toolchain config files, nested `.gitignore`, and non-C# project files under `src/`,
while allowing normal C# source additions.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.gate1_runner import PROTECTED_PATH_EXIT_CODE, check_protected_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
PROTECTED_SH = REPO_ROOT / "scripts" / "check_protected_paths.sh"


def _init_minimal_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "src").mkdir(parents=True, exist_ok=True)
    (path / "src" / "Solver.cs").write_text("public class Solver {}\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True)

    res = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


class TestAdv6ToolchainConfigProtection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_shell_checker(
        self, ws: Path, base_sha: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["bash", str(PROTECTED_SH), str(ws), str(PROTECTED_FILE)]
        if base_sha is not None:
            cmd.append(base_sha)
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_dotnet_toolchain_config_paths_are_rejected(self) -> None:
        blocked_paths = [
            "src/.editorconfig",
            "src/.globalconfig",
            "src/FootprintSim.Cli/FootprintSim.Cli.csproj.user",
            "src/Directory.Build.rsp",
            "src/global.json",
            "src/NuGet.Config",
            "src/nuget.config",
            "src/.config/dotnet-tools.json",
            "src/App.runsettings",
            "src/sub/.editorconfig",
            "src/Evil.fsproj",
            "src/sub/.gitignore",
        ]
        for idx, rel_path in enumerate(blocked_paths):
            with self.subTest(path=rel_path):
                ws = self.base / f"ws_blocked_{idx}"
                base_sha = _init_minimal_repo(ws)
                target = ws / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("# injected config\n", encoding="utf-8")

                violation = check_protected_paths(ws, PROTECTED_FILE, base_sha=base_sha)
                self.assertIsNotNone(violation)
                assert violation is not None
                self.assertIn(rel_path, violation.matched_paths)

                sh_res = self._run_shell_checker(ws, base_sha)
                self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
                self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_existing_directory_build_props_remains_rejected(self) -> None:
        ws = self.base / "ws_props_control"
        base_sha = _init_minimal_repo(ws)
        target = ws / "src" / "Directory.Build.props"
        target.write_text("<Project />\n", encoding="utf-8")

        violation = check_protected_paths(ws, PROTECTED_FILE, base_sha=base_sha)
        self.assertIsNotNone(violation)
        assert violation is not None
        self.assertIn("src/Directory.Build.props", violation.matched_paths)

        sh_res = self._run_shell_checker(ws, base_sha)
        self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
        self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_allowed_csharp_source_additions_pass(self) -> None:
        allowed_paths = [
            "src/Program.cs",
            "src/sub/Helper.cs",
        ]
        for idx, rel_path in enumerate(allowed_paths):
            with self.subTest(path=rel_path):
                ws = self.base / f"ws_allowed_{idx}"
                base_sha = _init_minimal_repo(ws)
                target = ws / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("public class Sample {}\n", encoding="utf-8")

                violation = check_protected_paths(ws, PROTECTED_FILE, base_sha=base_sha)
                self.assertIsNone(violation)

                sh_res = self._run_shell_checker(ws, base_sha)
                self.assertEqual(sh_res.returncode, 0)


if __name__ == "__main__":
    unittest.main()
