"""SWARM-ADV-11 tests: private forbidden-token loader and CLI `run` wiring."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

from orchestrator.leak_tokens import (
    ENV_FORBIDDEN_LEAK_TOKENS,
    ENV_FORBIDDEN_LEAK_TOKENS_FILE,
    load_forbidden_leak_tokens,
)
from orchestrator.main import cli_main

REPO_ROOT = Path(__file__).resolve().parent.parent
FREEZE_CONFIG_PATH = REPO_ROOT / "config" / "experiment_freeze.yaml"


def _isolated_env(home_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop(ENV_FORBIDDEN_LEAK_TOKENS, None)
    env.pop(ENV_FORBIDDEN_LEAK_TOKENS_FILE, None)
    env["HOME"] = str(home_dir)
    if extra:
        env.update(extra)
    return env


def _write_temp_node_paths(tmp_dir: Path) -> Path:
    for sub in ("state", "ledger_repo", "hidden_assets", "nuget_cache", "snapshots", "workdirs"):
        (tmp_dir / sub).mkdir(parents=True, exist_ok=True)

    node_paths = {
        "control_plane": {
            "host": "k8-plus",
            "base_dir": str(tmp_dir),
            "db_path": str(tmp_dir / "state" / "swarm.db"),
            "ledger_repo_dir": str(tmp_dir / "ledger_repo"),
            "hidden_assets_dir": str(tmp_dir / "hidden_assets"),
            "protected_paths_file": str(REPO_ROOT / "config" / "protected_paths.txt"),
            "gate1_profiles_dir": str(REPO_ROOT / "config" / "gate1_profiles"),
            "readonly_source_repo": "",
        },
        "compute_plane_mode_a": {
            "host": "evo-x3",
            "ssh_target": "",
            "path_mappings": [],
            "container_runtime": "docker",
            "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
            "nuget_cache_dir": str(tmp_dir / "nuget_cache"),
            "snapshots_dir": str(tmp_dir / "snapshots"),
            "workdirs_root": str(tmp_dir / "workdirs"),
            "strata_endpoint": "http://127.0.0.1:8080/v1/chat/completions",
            "strata_model_id": "qwen4-35b-a3b-q4_k_m",
            "os_ram_limit_gib": 61.4,
            "os_reserved_ram_gib": 21.4,
            "safety_margin_gib": 4.0,
            "msbuild_max_cpu_count": 2,
        },
        "compute_plane_mode_b": {
            "host": "k8-plus",
            "ssh_target": "",
            "path_mappings": [],
            "container_runtime": "docker",
            "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
            "nuget_cache_dir": str(tmp_dir / "nuget_cache"),
            "snapshots_dir": str(tmp_dir / "snapshots"),
            "workdirs_root": str(tmp_dir / "workdirs"),
            "msbuild_max_cpu_count": 2,
        },
        "gateway_and_backup": {
            "isolated_github_repo": "",
            "backup_git_mirror_remote": "",
            "backup_sqlite_rsync_target": "",
            "backup_staging_dir": "",
            "review_request_label": "swarm-review-requested",
        },
    }
    cfg_path = tmp_dir / "node_paths.yaml"
    cfg_path.write_text(yaml.safe_dump(node_paths, sort_keys=False), encoding="utf-8")
    return cfg_path


class TestAdv11ForbiddenTermsWiring(unittest.TestCase):
    def test_load_from_env_var_returns_generated_dummy_tokens(self) -> None:
        tok_a = f"dummy-leak-{uuid.uuid4().hex[:8]}"
        tok_b = f"dummy-leak-{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _isolated_env(
                Path(tmpdir),
                {ENV_FORBIDDEN_LEAK_TOKENS: f"{tok_a}, {tok_b}\n"},
            )
            with mock.patch.dict(os.environ, env, clear=True):
                loaded = load_forbidden_leak_tokens()
        self.assertEqual(loaded, [tok_a, tok_b])

    def test_load_missing_file_env_var_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_file = Path(tmpdir) / "does_not_exist.txt"
            env = _isolated_env(
                Path(tmpdir),
                {ENV_FORBIDDEN_LEAK_TOKENS_FILE: str(missing_file)},
            )
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    load_forbidden_leak_tokens()

    def test_load_empty_env_var_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for raw_val in ("", "   ", " , \n "):
                with self.subTest(raw_val=raw_val):
                    env = _isolated_env(
                        Path(tmpdir),
                        {ENV_FORBIDDEN_LEAK_TOKENS: raw_val},
                    )
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaises(ValueError):
                            load_forbidden_leak_tokens()

    def test_load_returns_none_when_unconfigured_and_no_default_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = _isolated_env(Path(tmpdir))
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertIsNone(load_forbidden_leak_tokens())

    def test_cli_run_wires_forbidden_terms_to_llm_client_and_state_machine(self) -> None:
        tok_a = f"dummy-cli-{uuid.uuid4().hex[:8]}"
        tok_b = f"dummy-cli-{uuid.uuid4().hex[:8]}"
        expected_terms = (tok_a, tok_b)

        llm_calls: list[dict[str, Any]] = []
        sm_calls: list[dict[str, Any]] = []

        class _FakeLLMClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                llm_calls.append({"args": args, "kwargs": kwargs})

        class _FakeStateMachine:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                sm_calls.append({"args": args, "kwargs": kwargs})

        class _FakeGate1Runner:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

        class _FakeScheduler:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def enqueue_matrix(self, task_ids: Any) -> None:
                pass

            def run_all_queued(self) -> list[Any]:
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            node_paths_file = _write_temp_node_paths(tmp)
            env = _isolated_env(
                tmp,
                {ENV_FORBIDDEN_LEAK_TOKENS: f"{tok_a},{tok_b}"},
            )
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("orchestrator.main.StrataHTTPClient", _FakeLLMClient),
                mock.patch("orchestrator.main.RunStateMachine", _FakeStateMachine),
                mock.patch("orchestrator.main.Gate1Runner", _FakeGate1Runner),
                mock.patch(
                    "orchestrator.main.create_execution_backend",
                    return_value=object(),
                ),
                mock.patch("orchestrator.main.ExperimentScheduler", _FakeScheduler),
                redirect_stdout(stdout_buf),
                redirect_stderr(stderr_buf),
            ):
                rc = cli_main(
                    [
                        "--freeze-config",
                        str(FREEZE_CONFIG_PATH),
                        "--node-paths",
                        str(node_paths_file),
                        "run",
                    ]
                )

        self.assertEqual(rc, 0, f"Unexpected stderr: {stderr_buf.getvalue()}")
        self.assertEqual(len(llm_calls), 1)
        self.assertEqual(len(sm_calls), 1)
        self.assertIsInstance(llm_calls[0]["kwargs"].get("forbidden_terms"), tuple)
        self.assertEqual(llm_calls[0]["kwargs"].get("forbidden_terms"), expected_terms)
        self.assertIsInstance(sm_calls[0]["kwargs"].get("forbidden_terms"), tuple)
        self.assertEqual(sm_calls[0]["kwargs"].get("forbidden_terms"), expected_terms)

    def test_cli_run_returns_25_and_skips_clients_on_missing_token_file(self) -> None:
        llm_calls: list[dict[str, Any]] = []
        sm_calls: list[dict[str, Any]] = []

        class _FakeLLMClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                llm_calls.append({"args": args, "kwargs": kwargs})

        class _FakeStateMachine:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                sm_calls.append({"args": args, "kwargs": kwargs})

        class _FakeGate1Runner:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

        class _FakeScheduler:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def run_all_queued(self) -> list[Any]:
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            node_paths_file = _write_temp_node_paths(tmp)
            missing_file = tmp / "missing_forbidden_tokens.txt"
            env = _isolated_env(
                tmp,
                {ENV_FORBIDDEN_LEAK_TOKENS_FILE: str(missing_file)},
            )
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("orchestrator.main.StrataHTTPClient", _FakeLLMClient),
                mock.patch("orchestrator.main.RunStateMachine", _FakeStateMachine),
                mock.patch("orchestrator.main.Gate1Runner", _FakeGate1Runner),
                mock.patch(
                    "orchestrator.main.create_execution_backend",
                    return_value=object(),
                ),
                mock.patch("orchestrator.main.ExperimentScheduler", _FakeScheduler),
                redirect_stdout(stdout_buf),
                redirect_stderr(stderr_buf),
            ):
                rc = cli_main(
                    [
                        "--freeze-config",
                        str(FREEZE_CONFIG_PATH),
                        "--node-paths",
                        str(node_paths_file),
                        "run",
                    ]
                )

        self.assertEqual(rc, 25)
        self.assertIn("FORBIDDEN_TOKEN_CONFIG_ERROR:", stderr_buf.getvalue())
        self.assertEqual(len(llm_calls), 0)
        self.assertEqual(len(sm_calls), 0)


if __name__ == "__main__":
    unittest.main()
