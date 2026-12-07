"""External private forbidden-token configuration loader for prompt leakage checks."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

ENV_FORBIDDEN_LEAK_TOKENS = "SWARM_FORBIDDEN_LEAK_TOKENS"
ENV_FORBIDDEN_LEAK_TOKENS_FILE = "SWARM_FORBIDDEN_LEAK_TOKENS_FILE"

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


def load_forbidden_leak_tokens() -> list[str] | None:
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
