-- Autonomous Multi-Agent Swarm Phase 1 - Canonical SQLite Schema
-- Reference: DESIGN.md Section 3, docs/SPEC_RECONCILIATION.md (SR-01, SR-03, SR-05, SR-12, SR-19)

PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;

-- 1. Experiment task definitions
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,               -- 'CAL-01', 'CAL-02', 'EVAL-01'..'EVAL-06'
    split TEXT NOT NULL CHECK (split IN ('calibration', 'evaluation')),
    snapshot_sha TEXT NOT NULL,             -- Isolated orphan initial commit SHA
    difficulty TEXT NOT NULL CHECK (difficulty IN ('S', 'M', 'L')),
    difficulty_weight INTEGER NOT NULL CHECK (difficulty_weight > 0),
    spec_path TEXT NOT NULL,                -- Anonymized agent-visible specification path
    gate1_profile_path TEXT NOT NULL,       -- Canonical CI command profile YAML
    hidden_eval_dir TEXT NOT NULL           -- Control plane 0700 isolated hidden test directory
);

-- 2. Experiment runs (2x2 four-arm comparison x tasks)
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    experiment_freeze_sha256 TEXT NOT NULL, -- SHA-256 of frozen config + prompts + protected paths
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    arm TEXT NOT NULL CHECK (arm IN (
        'G1_SINGLE_NO_CLOUD',               -- Single Qwen4 / No cloud review
        'G2_SINGLE_WITH_CLOUD',             -- Single Qwen4 / With cloud review
        'G3_MULTI_NO_CLOUD',                -- Multi Qwen4 / No cloud review
        'G4_MULTI_WITH_CLOUD'               -- Multi Qwen4 / With cloud review
    )),
    state TEXT NOT NULL CHECK (state IN (
        'QUEUED', 'GENERATING', 'GATE1_VERIFYING',
        'GATE2_REVIEWING', 'REFINING', 'COMPLETED_AGENT_PHASE', 'EVALUATED'
    )),
    -- Agent / swarm own final verdict (strictly separated from independent evaluation)
    agent_verdict TEXT CHECK (agent_verdict IN (
        'CLAIMED_VERIFIED',                 -- Self-claimed verified
        'CLAIMED_REFUTED',                  -- Refuted with evidence (Closed-Doors eligible)
        'EXHAUSTED',                        -- Search/retry budget exhausted (Operational)
        'TIMEOUT',                          -- Wall-clock limit exceeded (Operational)
        'RESOURCE_ABORTED',                 -- Memory guard / OOMKill / node fault (Operational)
        'BLOCKED_EXTERNAL'                  -- Cloud AI / GitHub external outage or format failure (Operational)
    )),
    agent_evidence_ref TEXT,                -- Required when agent_verdict = 'CLAIMED_REFUTED'
    selected_candidate_id TEXT,             -- Final selected candidate ID (if any)
    ledger_git_sha TEXT,                    -- Git ledger_repo commit anchor
    -- Mandatory operational & resource metrics
    wall_time_sec REAL NOT NULL DEFAULT 0.0,
    gpu_occupancy_sec REAL NOT NULL DEFAULT 0.0,
    cloud_wait_sec REAL NOT NULL DEFAULT 0.0,
    local_prompt_tokens INTEGER,
    local_completion_tokens INTEGER,
    cloud_prompt_tokens INTEGER,
    cloud_completion_tokens INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    CHECK (
        agent_verdict IS NULL
        OR agent_verdict != 'CLAIMED_REFUTED'
        OR (agent_evidence_ref IS NOT NULL AND length(trim(agent_evidence_ref)) > 0)
    )
);

-- 3. All generated candidate patches (both selected and rejected, for FN measurement)
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    iteration_no INTEGER NOT NULL CHECK (iteration_no >= 1),
    worker_slot TEXT NOT NULL,              -- e.g. 'qwen4-slot-1'
    patch_path TEXT NOT NULL,               -- ledger_repo/patches/<candidate_id>.patch
    patch_sha256 TEXT NOT NULL,             -- Canonical SHA-256 of patch content
    gate1_passed INTEGER NOT NULL CHECK (gate1_passed IN (0, 1)),
    gate1_duration_sec REAL,
    gate1_peak_rss_mib REAL,
    gate2_decision TEXT NOT NULL CHECK (gate2_decision IN (
        'NOT_APPLICABLE', 'PENDING', 'APPROVED', 'REQUEST_CHANGES', 'REFUTE_HYPOTHESIS', 'STALE_HASH', 'ERROR'
    )),
    disposition TEXT NOT NULL CHECK (disposition IN (
        'PENDING_GATE2',                    -- Intermediate state while awaiting Gate 2 (SR-03)
        'SELECTED_FINAL',                   -- Final selected candidate
        'REJECTED_BY_GATE1',                -- Rejected by mechanical verification
        'REJECTED_BY_GATE2',                -- Rejected by cloud review (primary FN target)
        'DISCARDED_BY_SELECTOR',            -- Discarded by G3/G4 parallel selector (FN target)
        'SUPERSEDED',                       -- Replaced by a later iteration
        'ABORTED_OPERATIONAL'               -- Run finalized by operational failure before Gate 2 decision (SR-19)
    )),
    rejection_reason TEXT,
    created_at TEXT NOT NULL,
    gate1_non_reproduced_paths TEXT         -- JSON array string of non-reproduced paths (NULL if Gate 1 skipped)
);

-- 4. Cloud AI review records (strictly bound to target patch SHA-256)
CREATE TABLE IF NOT EXISTS cloud_reviews (
    review_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
    reviewed_patch_sha256 TEXT NOT NULL,    -- Must match candidates.patch_sha256 for validity
    reviewer_model_id TEXT NOT NULL,        -- e.g. 'gemini-task-agent', 'claude-reviewer'
    decision TEXT NOT NULL CHECK (decision IN ('APPROVE', 'REQUEST_CHANGES', 'REFUTE_HYPOTHESIS', 'ERROR')),
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low', '')),
    remote_comment_id TEXT NOT NULL,        -- Isolated GitHub PR comment ID
    raw_review_path TEXT NOT NULL,          -- Raw review file path inside ledger_repo
    wait_time_sec REAL NOT NULL DEFAULT 0.0,
    is_hash_valid INTEGER NOT NULL CHECK (is_hash_valid IN (0, 1)),
    created_at TEXT NOT NULL
);

-- 5. Independent evaluator results (scores both selected and Gate 1-passed rejected candidates)
CREATE TABLE IF NOT EXISTS independent_evaluations (
    eval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL UNIQUE REFERENCES candidates(candidate_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    evaluated_patch_sha256 TEXT NOT NULL,
    hidden_tests_passed INTEGER NOT NULL CHECK (hidden_tests_passed IN (0, 1)),
    ci_full_harness_passed INTEGER NOT NULL CHECK (ci_full_harness_passed IN (0, 1)),
    -- Blind rubric scores (0..3 each; NULL until blind human/committee rubric scoring is recorded)
    spec_coverage_score INTEGER CHECK (spec_coverage_score BETWEEN 0 AND 3),
    minimality_score INTEGER CHECK (minimality_score BETWEEN 0 AND 3),
    root_cause_score INTEGER CHECK (root_cause_score BETWEEN 0 AND 3),
    independent_verdict TEXT NOT NULL CHECK (independent_verdict IN ('PASS', 'FAIL')),
    evaluator_log_path TEXT NOT NULL,
    evaluated_at TEXT NOT NULL
);

-- 6. Logical ledger of external operations (idem_key never varies across retries; SR-01)
CREATE TABLE IF NOT EXISTS external_ops (
    idem_key TEXT PRIMARY KEY,              -- sha256(run_id:logical_op_type:target_ref)[:24]
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    logical_op_type TEXT NOT NULL,          -- 'CREATE_PR', 'POST_REVIEW_REQUEST', 'LINEAR_SYNC'
    target_ref TEXT NOT NULL,               -- e.g. '<candidate_id>:<patch_sha256[:12]>'
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'COMMITTED', 'FAILED_PERMANENT')),
    remote_id TEXT,                         -- GitHub PR number / Comment ID / Issue ID
    created_at TEXT NOT NULL,
    committed_at TEXT
);

-- 7. Execution attempt history for external operations (attempt_no isolated here)
CREATE TABLE IF NOT EXISTS op_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key TEXT NOT NULL REFERENCES external_ops(idem_key),
    attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('SUCCESS', 'DUPLICATE_DETECTED', 'TRANSIENT_ERROR', 'FATAL_ERROR')),
    error_detail TEXT,
    UNIQUE(idem_key, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_runs_state ON runs(state);
CREATE INDEX IF NOT EXISTS idx_runs_task_arm ON runs(task_id, arm);
CREATE INDEX IF NOT EXISTS idx_candidates_run_id ON candidates(run_id);
CREATE INDEX IF NOT EXISTS idx_cloud_reviews_candidate ON cloud_reviews(candidate_id);
CREATE INDEX IF NOT EXISTS idx_external_ops_run_status ON external_ops(run_id, status);
