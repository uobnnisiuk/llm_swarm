"""Local LLM (Strata / Qwen4) client abstraction and deterministic mock implementation.

Reference: ARCHITECTURE.md Section 3, IMPLEMENTATION_PLAN.md Step 4.
No paid cloud API keys are required or assumed.
"""

from __future__ import annotations

import abc
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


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
    ) -> None:
        self.endpoint = endpoint
        self.model_id = model_id
        self.timeout_sec = timeout_sec

    def generate(self, request: GenerationRequest) -> GenerationResponse:
        system_prompt = (
            "You are a C# / .NET 8.0 software engineering agent working inside an isolated "
            "workspace. Only edit files under src/. NEVER modify .github/, AGENTS.md, "
            "global.json, Directory.Build.*, .sln, .csproj, scripts/, tools/, or tests/. "
            "Return JSON with keys: file_edits (map of relative path -> full file content), "
            "rationale (string), refute_hypothesis (bool), refutation_evidence (string or null)."
        )
        user_prompt = (
            f"Task ID: {request.task_id}\n"
            f"Iteration: {request.iteration_no} (Slot: {request.worker_slot})\n\n"
            f"Specification:\n{request.spec_text}\n"
        )
        if request.feedback:
            user_prompt += f"\nPrevious Gate 1 / Gate 2 Feedback:\n{request.feedback}\n"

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
