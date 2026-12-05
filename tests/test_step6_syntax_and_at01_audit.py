"""Step 6 tests: AT-01 production non-interference, leakage guard, and mechanical syntax checks."""

from __future__ import annotations

import json
import os
import py_compile
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.config import load_experiment_freeze, load_node_paths
from scripts.snapshot_builder import (
    build_stripped_tarball,
    materialize_isolated_workspace,
    verify_single_commit_history,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

ENV_FORBIDDEN_LEAK_TOKENS = "SWARM_FORBIDDEN_LEAK_TOKENS"
ENV_FORBIDDEN_LEAK_TOKENS_FILE = "SWARM_FORBIDDEN_LEAK_TOKENS_FILE"
ENV_NODE_PATHS_FILE = "SWARM_NODE_PATHS_FILE"
ENV_READONLY_SOURCE_REPO = "SWARM_READONLY_SOURCE_REPO"

DEFAULT_PRIVATE_TOKEN_FILENAMES: tuple[str, ...] = (
    "forbidden_leak_tokens.yaml",
    "forbidden_leak_tokens.yml",
    "forbidden_leak_tokens.txt",
)


def _parse_token_file(path: Path) -> list[str]:
    """Load forbidden leakage tokens from a YAML or line-delimited text file outside the repo."""
    if not path.is_file():
        raise ValueError(f"Forbidden-token file does not exist or is not a file: {path}")

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read forbidden-token file {path}: {exc}") from exc

    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in forbidden-token file {path}: {exc}") from exc

        if isinstance(data, dict):
            raw_tokens = data.get("forbidden_leak_tokens")
            if not isinstance(raw_tokens, list):
                raise ValueError(
                    f"YAML mapping in {path} must contain a 'forbidden_leak_tokens' list"
                )
        elif isinstance(data, list):
            raw_tokens = data
        else:
            raise ValueError(
                f"Expected YAML list or mapping with 'forbidden_leak_tokens' in {path}"
            )

        tokens: list[str] = []
        for item in raw_tokens:
            if not isinstance(item, str):
                raise ValueError(f"Non-string token entry in {path}: {item!r}")
            stripped = item.strip()
            if stripped:
                tokens.append(stripped)
    else:
        # Treat every non-empty line literally so tokens starting with '#' are preserved.
        tokens = [line.strip() for line in text.splitlines() if line.strip()]

    if not tokens:
        raise ValueError(f"No valid forbidden tokens found in {path}")
    return tokens


def _load_forbidden_leak_tokens() -> list[str] | None:
    """Resolve forbidden leakage tokens from env vars or an external config file.

    Returns None when no private config is configured.
    Raises ValueError when an explicitly configured source or existing file is missing/invalid.
    """
    if ENV_FORBIDDEN_LEAK_TOKENS in os.environ:
        raw = os.environ[ENV_FORBIDDEN_LEAK_TOKENS]
        tokens = [
            tok.strip()
            for line in raw.splitlines()
            for tok in line.split(",")
            if tok.strip()
        ]
        if not tokens:
            raise ValueError(
                f"{ENV_FORBIDDEN_LEAK_TOKENS} is set but contains no valid tokens"
            )
        return tokens

    if ENV_FORBIDDEN_LEAK_TOKENS_FILE in os.environ:
        raw_path = os.environ[ENV_FORBIDDEN_LEAK_TOKENS_FILE].strip()
        if not raw_path:
            raise ValueError(f"{ENV_FORBIDDEN_LEAK_TOKENS_FILE} is set but empty")
        return _parse_token_file(Path(raw_path).expanduser())

    default_dir = Path.home() / ".config" / "swarm-phase1"
    for filename in DEFAULT_PRIVATE_TOKEN_FILENAMES:
        candidate = default_dir / filename
        if candidate.exists():
            return _parse_token_file(candidate)

    return None


def _resolve_readonly_source_repo() -> Path | None:
    """Resolve read-only source repository path via env override or node_paths config."""
    if ENV_READONLY_SOURCE_REPO in os.environ:
        raw_repo = os.environ[ENV_READONLY_SOURCE_REPO].strip()
        if raw_repo:
            return Path(raw_repo).expanduser()

    if ENV_NODE_PATHS_FILE in os.environ:
        raw_cfg = os.environ[ENV_NODE_PATHS_FILE].strip()
        if not raw_cfg:
            raise ValueError(f"{ENV_NODE_PATHS_FILE} is set but empty")
        cfg_path = Path(raw_cfg).expanduser()
        if not cfg_path.is_file():
            raise ValueError(f"{ENV_NODE_PATHS_FILE} does not exist: {cfg_path}")
    else:
        cfg_path = REPO_ROOT / "config" / "node_paths.yaml"

    node_paths = load_node_paths(cfg_path)
    raw_repo = str(
        node_paths.get("control_plane", {}).get("readonly_source_repo", "") or ""
    ).strip()
    return Path(raw_repo).expanduser() if raw_repo else None


class TestStep6SyntaxAndAT01Audit(unittest.TestCase):
    def test_at01_no_production_write_target_or_paid_api_key_assumption(self) -> None:
        # 1. Config files load cleanly and do not target production repo or hardcode local paths
        freeze = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
        node_paths = load_node_paths(REPO_ROOT / "config" / "node_paths.yaml")
        self.assertEqual(freeze.execution_mode.value, "MODE_A_EVO")
        self.assertEqual(node_paths["gateway_and_backup"]["isolated_github_repo"], "")
        self.assertEqual(node_paths["control_plane"]["readonly_source_repo"], "")

        # 2. Scan code & configs for paid API key assumptions
        forbidden_api_tokens = [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
        ]
        scan_dirs = [
            REPO_ROOT / "config",
            REPO_ROOT / "orchestrator",
            REPO_ROOT / "scripts",
            REPO_ROOT / "systemd",
            REPO_ROOT / "state",
        ]
        for root_dir in scan_dirs:
            for p in sorted(root_dir.rglob("*")):
                if p.is_dir() or "__pycache__" in p.parts or p.suffix == ".pyc":
                    continue
                content = p.read_text(encoding="utf-8")
                for tok in forbidden_api_tokens:
                    if tok in content:
                        self.fail(
                            f"Paid API key assumption {tok!r} found in {p.relative_to(REPO_ROOT)}"
                        )

        # 3. Verify systemd slice does not touch/overwrite existing production units
        slice_path = REPO_ROOT / "systemd" / "swarm-exp-llm.slice"
        slice_text = slice_path.read_text(encoding="utf-8")
        self.assertIn("MemoryMax=30G", slice_text)
        if "systemctl stop" in slice_text:
            self.fail(
                f"Forbidden directive 'systemctl stop' found in {slice_path.relative_to(REPO_ROOT)}"
            )

    def test_at01_no_forbidden_leak_tokens(self) -> None:
        """Scan tracked code, configs, and tests for externalized private leakage tokens."""
        try:
            forbidden_leak_tokens = _load_forbidden_leak_tokens()
        except ValueError as exc:
            self.fail(f"Invalid private forbidden-token configuration: {exc}")

        if forbidden_leak_tokens is None:
            self.skipTest(
                "Private forbidden-token config not found; set "
                f"{ENV_FORBIDDEN_LEAK_TOKENS}, {ENV_FORBIDDEN_LEAK_TOKENS_FILE}, "
                "or create ~/.config/swarm-phase1/forbidden_leak_tokens.txt"
            )

        scan_dirs = [
            REPO_ROOT / "config",
            REPO_ROOT / "orchestrator",
            REPO_ROOT / "scripts",
            REPO_ROOT / "systemd",
            REPO_ROOT / "state",
            REPO_ROOT / "tests",
        ]
        for root_dir in scan_dirs:
            for p in sorted(root_dir.rglob("*")):
                if p.is_dir() or "__pycache__" in p.parts or p.suffix == ".pyc":
                    continue
                content = p.read_text(encoding="utf-8")
                for idx, tok in enumerate(forbidden_leak_tokens):
                    if tok in content:
                        self.fail(
                            f"Forbidden leak token at index {idx} found in {p.relative_to(REPO_ROOT)}"
                        )

    def test_at02_real_readonly_cal_commits_strip_history_cleanly(self) -> None:
        """If read-only source repo is configured and present locally, verify CAL-01/CAL-02 stripping."""
        try:
            readonly_repo = _resolve_readonly_source_repo()
        except (ValueError, yaml.YAMLError) as exc:
            self.fail(f"Invalid node_paths configuration: {exc}")

        if readonly_repo is None:
            self.skipTest(
                "Read-only source repo not configured; set control_plane.readonly_source_repo "
                f"in node_paths config or {ENV_READONLY_SOURCE_REPO}"
            )
        if not readonly_repo.exists() or not (readonly_repo / ".git").exists():
            self.fail(
                f"Configured read-only source repo not found or not a git repository: {readonly_repo}"
            )

        for task_id, base_sha in [
            ("CAL-01", "18ed7c560747c429d24765d40ea9bfd5f8b8f114"),
            ("CAL-02", "22e36d1e7e3e6678dba4e7d66d3a210e1cd796dc"),
        ]:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                tar_p = build_stripped_tarball(
                    readonly_repo, base_sha, tmp / f"{task_id}.tar"
                )
                ws = tmp / "ws"
                iso_sha = materialize_isolated_workspace(tar_p, ws)
                self.assertNotEqual(iso_sha, base_sha)
                ok, count = verify_single_commit_history(ws)
                self.assertTrue(ok)
                self.assertEqual(count, 1)
                self.assertTrue((ws / "FootprintSim.sln").exists())
                self.assertTrue((ws / ".github" / "workflows" / "ci.yml").exists())

    def test_mechanical_syntax_validation_sql_yaml_json_shell_python(self) -> None:
        # 1. SQL syntax & execution check in SQLite
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "syntax_check.db"
            conn = sqlite3.connect(str(db_file))
            try:
                sql = (REPO_ROOT / "state" / "schema.sql").read_text(encoding="utf-8")
                conn.executescript(sql)
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for expected in (
                    "tasks",
                    "runs",
                    "candidates",
                    "cloud_reviews",
                    "independent_evaluations",
                    "external_ops",
                    "op_attempts",
                ):
                    self.assertIn(expected, tables)
            finally:
                conn.close()

        # 2. All YAML files parse cleanly
        yaml_files = list((REPO_ROOT / "config").rglob("*.yaml"))
        self.assertGreaterEqual(len(yaml_files), 4)
        for yf in yaml_files:
            parsed = yaml.safe_load(yf.read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict, f"Invalid YAML mapping: {yf}")

        # 3. All JSON files parse cleanly (if any)
        for jf in REPO_ROOT.rglob("*.json"):
            if ".git" in jf.parts:
                continue
            json.loads(jf.read_text(encoding="utf-8"))

        # 4. All shell scripts pass `bash -n`
        sh_files = list((REPO_ROOT / "scripts").glob("*.sh"))
        self.assertGreaterEqual(len(sh_files), 1)
        for sf in sh_files:
            res = subprocess.run(["bash", "-n", str(sf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"bash -n failed for {sf}: {res.stderr}")

        # 5. All Python files compile cleanly
        for pf in REPO_ROOT.rglob("*.py"):
            if ".git" in pf.parts or "__pycache__" in pf.parts:
                continue
            py_compile.compile(str(pf), doraise=True)


if __name__ == "__main__":
    unittest.main()
