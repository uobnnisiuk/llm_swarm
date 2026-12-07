"""Canonical data models, enums, and constants for Swarm Phase 1."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Arm(str, Enum):
    G1_SINGLE_NO_CLOUD = "G1_SINGLE_NO_CLOUD"
    G2_SINGLE_WITH_CLOUD = "G2_SINGLE_WITH_CLOUD"
    G3_MULTI_NO_CLOUD = "G3_MULTI_NO_CLOUD"
    G4_MULTI_WITH_CLOUD = "G4_MULTI_WITH_CLOUD"

    @property
    def is_multi(self) -> bool:
        return self in (Arm.G3_MULTI_NO_CLOUD, Arm.G4_MULTI_WITH_CLOUD)

    @property
    def uses_cloud(self) -> bool:
        return self in (Arm.G2_SINGLE_WITH_CLOUD, Arm.G4_MULTI_WITH_CLOUD)


class RunState(str, Enum):
    QUEUED = "QUEUED"
    GENERATING = "GENERATING"
    GATE1_VERIFYING = "GATE1_VERIFYING"
    GATE2_REVIEWING = "GATE2_REVIEWING"
    REFINING = "REFINING"
    COMPLETED_AGENT_PHASE = "COMPLETED_AGENT_PHASE"
    EVALUATED = "EVALUATED"

    @classmethod
    def active_states(cls) -> tuple[RunState, ...]:
        return (
            cls.GENERATING,
            cls.GATE1_VERIFYING,
            cls.GATE2_REVIEWING,
            cls.REFINING,
        )


class AgentVerdict(str, Enum):
    CLAIMED_VERIFIED = "CLAIMED_VERIFIED"
    CLAIMED_REFUTED = "CLAIMED_REFUTED"
    EXHAUSTED = "EXHAUSTED"
    TIMEOUT = "TIMEOUT"
    RESOURCE_ABORTED = "RESOURCE_ABORTED"
    BLOCKED_EXTERNAL = "BLOCKED_EXTERNAL"

    @property
    def is_operational_failure(self) -> bool:
        return self in (
            AgentVerdict.EXHAUSTED,
            AgentVerdict.TIMEOUT,
            AgentVerdict.RESOURCE_ABORTED,
            AgentVerdict.BLOCKED_EXTERNAL,
        )


class Gate2Decision(str, Enum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REQUEST_CHANGES = "REQUEST_CHANGES"
    REFUTE_HYPOTHESIS = "REFUTE_HYPOTHESIS"
    STALE_HASH = "STALE_HASH"
    ERROR = "ERROR"


class CandidateDisposition(str, Enum):
    PENDING_GATE2 = "PENDING_GATE2"
    SELECTED_FINAL = "SELECTED_FINAL"
    REJECTED_BY_GATE1 = "REJECTED_BY_GATE1"
    REJECTED_BY_GATE2 = "REJECTED_BY_GATE2"
    DISCARDED_BY_SELECTOR = "DISCARDED_BY_SELECTOR"
    SUPERSEDED = "SUPERSEDED"
    ABORTED_OPERATIONAL = "ABORTED_OPERATIONAL"


class ExecutionMode(str, Enum):
    MODE_A_EVO = "MODE_A_EVO"
    MODE_B_K8_BUILD_SPLIT = "MODE_B_K8_BUILD_SPLIT"


class ExternalOpStatus(str, Enum):
    PENDING = "PENDING"
    COMMITTED = "COMMITTED"
    FAILED_PERMANENT = "FAILED_PERMANENT"


class AttemptOutcome(str, Enum):
    SUCCESS = "SUCCESS"
    DUPLICATE_DETECTED = "DUPLICATE_DETECTED"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    FATAL_ERROR = "FATAL_ERROR"


DIFFICULTY_WEIGHTS: dict[str, int] = {"S": 1, "M": 3, "L": 8}

FORBIDDEN_PRODUCTION_REPOS: tuple[str, ...] = (
    "uobnnisiuk/footprint-sim",
    "github.com/uobnnisiuk/footprint-sim",
    "github.com:uobnnisiuk/footprint-sim",
)


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    split: str
    snapshot_sha: str
    difficulty: str
    difficulty_weight: int
    spec_path: str
    gate1_profile_path: str
    hidden_eval_dir: str


@dataclass
class RunRecord:
    run_id: str
    experiment_freeze_sha256: str
    task_id: str
    arm: str
    state: str
    agent_verdict: str | None = None
    agent_evidence_ref: str | None = None
    selected_candidate_id: str | None = None
    ledger_git_sha: str | None = None
    wall_time_sec: float = 0.0
    gpu_occupancy_sec: float = 0.0
    cloud_wait_sec: float = 0.0
    local_prompt_tokens: int | None = None
    local_completion_tokens: int | None = None
    cloud_prompt_tokens: int | None = None
    cloud_completion_tokens: int | None = None
    retry_count: int = 0
    started_at: str | None = None
    finished_at: str | None = None


@dataclass
class CandidateRecord:
    candidate_id: str
    run_id: str
    iteration_no: int
    worker_slot: str
    patch_path: str
    patch_sha256: str
    gate1_passed: int
    gate1_duration_sec: float | None
    gate1_peak_rss_mib: float | None
    gate2_decision: str
    disposition: str
    rejection_reason: str | None
    created_at: str
    gate1_non_reproduced_paths: str | None = None


@dataclass
class CloudReviewRecord:
    review_id: str
    run_id: str
    candidate_id: str
    reviewed_patch_sha256: str
    reviewer_model_id: str
    decision: str
    confidence: str
    remote_comment_id: str
    raw_review_path: str
    wait_time_sec: float
    is_hash_valid: int
    created_at: str


@dataclass
class IndependentEvaluationRecord:
    candidate_id: str
    run_id: str
    evaluated_patch_sha256: str
    hidden_tests_passed: int
    ci_full_harness_passed: int
    spec_coverage_score: int | None
    minimality_score: int | None
    root_cause_score: int | None
    independent_verdict: str
    evaluator_log_path: str
    evaluated_at: str
    eval_id: int | None = None


@dataclass
class BudgetsConfig:
    max_wall_time_per_run_sec: float = 1800.0
    max_retries_per_run: int = 4
    max_same_error_hash_repeats: int = 2
    parallel_slots_g3_g4: int = 2
    cloud_review_timeout_sec: float = 900.0
    container_memory_limit_gib: float = 6.0
    strata_host_ram_limit_gib: float = 30.0


@dataclass
class CloudReviewConfig:
    require_exact_patch_sha256: bool = True
    max_format_repair_requests: int = 2
    poll_interval_sec: float = 15.0


@dataclass
class ExperimentFreezeConfig:
    freeze_version: str
    execution_mode: ExecutionMode
    arms_enabled: list[Arm]
    budgets: BudgetsConfig
    cloud_review: CloudReviewConfig
    backup_policy_mode: str = "SYNC_ON_STATE_COMMIT"
    raw: dict[str, Any] = field(default_factory=dict)
