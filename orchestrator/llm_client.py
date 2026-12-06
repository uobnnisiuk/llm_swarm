"""Local LLM (Strata / Qwen4) client abstraction and deterministic mock implementation.

Reference: ARCHITECTURE.md Section 3, IMPLEMENTATION_PLAN.md Step 4.
No paid cloud API keys are required or assumed.
"""

from __future__ import annotations

import abc
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from orchestrator.config import load_protected_patterns

DEFAULT_MAX_CONTEXT_CHARS = 48_000
DEFAULT_MAX_PREVIOUS_PATCH_CHARS = 12_000
DEFAULT_PROTECTED_PATHS_FILE = (
    Path(__file__).resolve().parent.parent / "config" / "protected_paths.txt"
)
TRUNCATION_MARKER = "\n... [TRUNCATED] ...\n"

_BUILTIN_PROTECTED_PATTERNS: tuple[str, ...] = (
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
_FALLBACK_PROTECTED_PATTERNS: tuple[str, ...] = (
    r"^\.github/",
    r"^\.gitignore$",
    r"^AGENTS\.md$",
    r"^global\.json$",
    r"\.sln$",
    r"\.csproj$",
    r"^scripts/",
    r"^tools/",
    r"^tests/",
)
_HIDDEN_OR_BUILD_DIR_RE = re.compile(
    r"(?i)^(\..*|hidden.*|eval_assets|evaluation_assets|bin|obj)$"
)
_HIDDEN_PATH_RE = re.compile(
    r"(?i)(^|/)(hidden(_assets|_eval|_tests?)?|eval_assets|evaluation_assets)(/|$)"
)
_DIFF_SRC_PATH_RE = re.compile(r"^(?:diff --git a/(src/\S+) b/(src/\S+)|\+\+\+ b/(src/\S+))$")


class LocalLLMResourceError(RuntimeError):
    """Raised when local Strata engine suffers OOM, memory-guard kill, or unreachable fault."""


@dataclass
class GenerationRequest:
    run_id: str
    task_id: str
    iteration_no: int
    worker_slot: str
    spec_text: str
    feedback: str = ""
    workdir: Path | None = None
    source_files: dict[str, str] = field(default_factory=dict)
    previous_candidate_id: str | None = None
    previous_patch_text: str = ""
    context_metadata: dict[str, Any] = field(default_factory=dict)
    forbidden_terms: tuple[str, ...] = ()


def _compile_protected_regexes(protected_paths_file: Path | None = None) -> list[re.Pattern[str]]:
    patterns: list[str] = list(_BUILTIN_PROTECTED_PATTERNS)
    target_file = (
        Path(protected_paths_file)
        if protected_paths_file is not None
        else DEFAULT_PROTECTED_PATHS_FILE
    )
    if target_file.is_file():
        patterns.extend(load_protected_patterns(target_file))
    else:
        patterns.extend(_FALLBACK_PROTECTED_PATTERNS)
    compiled: list[re.Pattern[str]] = []
    seen: set[str] = set()
    for pat in patterns:
        if pat in seen:
            continue
        seen.add(pat)
        flags = re.IGNORECASE if pat in _BUILTIN_PROTECTED_PATTERNS else 0
        compiled.append(re.compile(pat, flags))
    return compiled


def _extract_patch_paths(patch_text: str) -> set[str]:
    paths: set[str] = set()
    for line in (patch_text or "").splitlines():
        m = _DIFF_SRC_PATH_RE.match(line.strip())
        if not m:
            continue
        for grp in m.groups():
            if grp:
                paths.add(grp)
    return paths


def collect_source_context(
    workdir: Path | None,
    *,
    spec_text: str = "",
    feedback: str = "",
    previous_patch_text: str = "",
    max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    protected_paths_file: Path | None = None,
    forbidden_terms: Sequence[str] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Collect allowed `src/` source files from workdir with leak prevention and budget enforcement."""
    budget = max(0, int(max_context_chars))
    metadata: dict[str, Any] = {
        "truncated": False,
        "max_context_chars": budget,
        "total_source_chars": 0,
        "included_files": [],
        "truncated_files": [],
        "omitted_files": [],
        "excluded_protected_count": 0,
        "excluded_hidden_count": 0,
        "excluded_leak_count": 0,
    }
    if workdir is None:
        return {}, metadata

    base = Path(workdir).resolve()
    allowed_dir = base / "src"
    if not allowed_dir.exists() or not allowed_dir.is_dir() or allowed_dir.is_symlink():
        return {}, metadata
    allowed_root = allowed_dir.resolve()
    if base not in allowed_root.parents:
        return {}, metadata

    protected_regexes = _compile_protected_regexes(protected_paths_file)
    lower_forbidden = [t.lower() for t in (forbidden_terms or ()) if t]

    candidates: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(str(allowed_root), followlinks=False):
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            full_dir = os.path.join(dirpath, dname)
            if os.path.islink(full_dir):
                metadata["excluded_protected_count"] += 1
                continue
            if _HIDDEN_OR_BUILD_DIR_RE.match(dname):
                metadata["excluded_hidden_count"] += 1
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            full_path = os.path.join(dirpath, fname)
            if os.path.islink(full_path):
                metadata["excluded_protected_count"] += 1
                continue
            resolved = Path(full_path).resolve()
            if allowed_root not in resolved.parents:
                metadata["excluded_protected_count"] += 1
                continue
            rel_path = resolved.relative_to(base).as_posix()
            if not rel_path.startswith("src/"):
                metadata["excluded_protected_count"] += 1
                continue
            if any(part.startswith(".") for part in Path(rel_path).parts) or _HIDDEN_PATH_RE.search(
                rel_path
            ):
                metadata["excluded_hidden_count"] += 1
                continue
            if any(rx.search(rel_path) for rx in protected_regexes):
                metadata["excluded_protected_count"] += 1
                continue
            try:
                raw = resolved.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if lower_forbidden:
                lower_rel = rel_path.lower()
                lower_content = content.lower()
                if any(term in lower_rel or term in lower_content for term in lower_forbidden):
                    metadata["excluded_leak_count"] += 1
                    continue
            candidates.append((rel_path, content))

    mention_corpus = f"{spec_text}\n{feedback}"
    prev_patch_paths = _extract_patch_paths(previous_patch_text)

    def _priority_key(item: tuple[str, str]) -> tuple[int, str]:
        rel_path = item[0]
        basename = Path(rel_path).name
        if rel_path in mention_corpus or (basename and basename in mention_corpus):
            return (0, rel_path)
        if rel_path in prev_patch_paths:
            return (1, rel_path)
        return (2, rel_path)

    candidates.sort(key=_priority_key)

    source_files: dict[str, str] = {}
    total_chars = 0
    for rel_path, content in candidates:
        if total_chars + len(content) <= budget:
            source_files[rel_path] = content
            total_chars += len(content)
            metadata["included_files"].append(rel_path)
            continue

        metadata["truncated"] = True
        remaining = budget - total_chars
        if remaining >= len(TRUNCATION_MARKER) + 16:
            clipped = content[: remaining - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
            source_files[rel_path] = clipped
            total_chars += len(clipped)
            metadata["included_files"].append(rel_path)
            metadata["truncated_files"].append(rel_path)
        else:
            metadata["omitted_files"].append(rel_path)

    metadata["total_source_chars"] = total_chars
    return source_files, metadata


def build_generation_messages(
    request: GenerationRequest,
    *,
    max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    max_previous_patch_chars: int = DEFAULT_MAX_PREVIOUS_PATCH_CHARS,
    protected_paths_file: Path | None = None,
    forbidden_terms: Sequence[str] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) with allowed source files and previous candidate diff."""
    system_prompt = (
        "You are a C# / .NET 8.0 software engineering agent working inside an isolated "
        "workspace. Only edit files under src/. NEVER modify .github/, AGENTS.md, "
        "global.json, Directory.Build.*, .sln, .csproj, scripts/, tools/, or tests/. "
        "Return JSON with keys: file_edits (map of relative path -> full file content), "
        "rationale (string), refute_hypothesis (bool), refutation_evidence (string or null)."
    )

    combined_forbidden = tuple(
        t for t in (*tuple(forbidden_terms or ()), *tuple(request.forbidden_terms or ())) if t
    )
    protected_regexes = _compile_protected_regexes(protected_paths_file)
    lower_forbidden = [t.lower() for t in combined_forbidden]

    source_files = request.source_files
    metadata = dict(request.context_metadata)
    if not source_files and request.workdir is not None:
        source_files, collected_meta = collect_source_context(
            request.workdir,
            spec_text=request.spec_text,
            feedback=request.feedback,
            previous_patch_text=request.previous_patch_text,
            max_context_chars=max_context_chars,
            protected_paths_file=protected_paths_file,
            forbidden_terms=combined_forbidden,
        )
        for k, v in collected_meta.items():
            metadata.setdefault(k, v)
        if not request.context_metadata:
            request.context_metadata = dict(metadata)

    # Defense-in-depth: filter caller-supplied source_files as well.
    filtered_source_files: dict[str, str] = {}
    for rel_path, content in source_files.items():
        if not rel_path or "\\" in rel_path:
            continue
        rel_obj = Path(rel_path)
        if rel_obj.is_absolute() or ".." in rel_obj.parts or not rel_path.startswith("src/"):
            continue
        if any(part.startswith(".") for part in rel_obj.parts) or _HIDDEN_PATH_RE.search(rel_path):
            continue
        if any(rx.search(rel_path) for rx in protected_regexes):
            continue
        if lower_forbidden:
            low_rel = rel_path.lower()
            low_content = content.lower()
            if any(term in low_rel or term in low_content for term in lower_forbidden):
                continue
        filtered_source_files[rel_path] = content
    source_files = filtered_source_files

    parts: list[str] = [
        f"Task ID: {request.task_id}\n"
        f"Iteration: {request.iteration_no} (Slot: {request.worker_slot})\n\n"
        f"Specification:\n{request.spec_text}\n"
    ]

    if request.feedback:
        parts.append(f"\nPrevious Gate 1 / Gate 2 Feedback:\n{request.feedback}\n")

    if request.previous_patch_text:
        prev_patch = request.previous_patch_text
        prev_limit = max(0, int(max_previous_patch_chars))
        if prev_limit and len(prev_patch) > prev_limit:
            if prev_limit > len(TRUNCATION_MARKER):
                prev_patch = (
                    prev_patch[: prev_limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
                )
            else:
                prev_patch = prev_patch[:prev_limit]
            metadata["previous_patch_truncated"] = True
        cand_label = request.previous_candidate_id or "previous"
        parts.append(
            f"\nPrevious Candidate Diff ({cand_label}):\n```diff\n{prev_patch}\n```\n"
        )

    if source_files:
        file_blocks = ["\nAllowed Workspace Source Files (src/):"]
        for rel_path, content in source_files.items():
            file_blocks.append(f"--- FILE: {rel_path} ---\n{content}")
        if metadata.get("truncated"):
            file_blocks.append(
                f"[Context truncated to {metadata.get('max_context_chars', max_context_chars)} chars; "
                f"truncated_files={metadata.get('truncated_files', [])}, "
                f"omitted_files={metadata.get('omitted_files', [])}]"
            )
        parts.append("\n".join(file_blocks) + "\n")

    user_prompt = "".join(parts)
    if lower_forbidden:
        low_prompt = user_prompt.lower()
        leaked = [t for t in combined_forbidden if t.lower() in low_prompt]
        if leaked:
            raise ValueError(
                f"Forbidden leakage term(s) detected in generation prompt: {leaked}"
            )
    return system_prompt, user_prompt


@dataclass
class GenerationResponse:
    file_edits: dict[str, str] = field(default_factory=dict)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    gpu_occupancy_sec: float = 0.0
    refute_hypothesis: bool = False
    refutation_evidence: str | None = None
    rationale: str = ""


class LocalLLMClient(abc.ABC):
    """Interface for local Strata Qwen4 inference slots."""

    @abc.abstractmethod
    def generate(self, request: GenerationRequest) -> GenerationResponse:
        ...

    def select_best_candidate(
        self,
        passed_candidates: list[dict[str, Any]],
        spec_text: str,
    ) -> str:
        """Select the best candidate_id among Gate 1-passed parallel candidates (G3/G4).

        Default deterministic policy: fewest diff lines (minimality), then fastest Gate 1,
        then lexical candidate_id for determinism.
        """
        if not passed_candidates:
            raise ValueError("passed_candidates must not be empty")
        ranked = sorted(
            passed_candidates,
            key=lambda c: (
                len(str(c.get("patch_text", "")).splitlines()),
                float(c.get("gate1_duration_sec") or 0.0),
                str(c["candidate_id"]),
            ),
        )
        return str(ranked[0]["candidate_id"])


class StrataHTTPClient(LocalLLMClient):
    """OpenAI-compatible local Strata client targeting EVO-X3 (zero paid API billing)."""

    def __init__(
        self,
        endpoint: str,
        model_id: str = "qwen4-35b-a3b-q4_k_m",
        timeout_sec: float = 300.0,
        *,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_previous_patch_chars: int = DEFAULT_MAX_PREVIOUS_PATCH_CHARS,
        protected_paths_file: Path | None = None,
        forbidden_terms: Sequence[str] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.model_id = model_id
        self.timeout_sec = timeout_sec
        self.max_context_chars = max_context_chars
        self.max_previous_patch_chars = max_previous_patch_chars
        self.protected_paths_file = protected_paths_file
        self.forbidden_terms = tuple(forbidden_terms or ())

    def build_messages(self, request: GenerationRequest) -> tuple[str, str]:
        return build_generation_messages(
            request,
            max_context_chars=self.max_context_chars,
            max_previous_patch_chars=self.max_previous_patch_chars,
            protected_paths_file=self.protected_paths_file,
            forbidden_terms=self.forbidden_terms,
        )

    def generate(self, request: GenerationRequest) -> GenerationResponse:
        system_prompt, user_prompt = self.build_messages(request)

        payload = {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2 if request.worker_slot.endswith("-1") else 0.5,
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LocalLLMResourceError(f"Strata inference error: {exc}") from exc
        gpu_sec = round(time.monotonic() - t0, 4)

        usage = body.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        prompt_tokens = (
            int(raw_pt)
            if raw_pt is not None and not isinstance(raw_pt, bool)
            else None
        )
        completion_tokens = (
            int(raw_ct)
            if raw_ct is not None and not isinstance(raw_ct, bool)
            else None
        )
        content = body["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return GenerationResponse(
            file_edits={str(k): str(v) for k, v in (parsed.get("file_edits") or {}).items()},
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            gpu_occupancy_sec=gpu_sec,
            refute_hypothesis=bool(parsed.get("refute_hypothesis", False)),
            refutation_evidence=parsed.get("refutation_evidence"),
            rationale=str(parsed.get("rationale", "")),
        )


class MockLLMClient(LocalLLMClient):
    """Scriptable local LLM client for Agy unit and integration tests."""

    def __init__(
        self,
        handler: Callable[[GenerationRequest], GenerationResponse],
        selector: Callable[[list[dict[str, Any]], str], str] | None = None,
    ) -> None:
        self._handler = handler
        self._selector = selector

    def generate(self, request: GenerationRequest) -> GenerationResponse:
        return self._handler(request)

    def select_best_candidate(
        self,
        passed_candidates: list[dict[str, Any]],
        spec_text: str,
    ) -> str:
        if self._selector:
            return self._selector(passed_candidates, spec_text)
        return super().select_best_candidate(passed_candidates, spec_text)
