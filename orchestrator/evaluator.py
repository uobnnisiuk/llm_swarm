"""Independent Evaluator: physically isolated Hidden Test execution for selected and rejected candidates.

Reference: DESIGN.md Section 7, EXPERIMENT_PROTOCOL.md Section 4, ACCEPTANCE_TESTS.md AT-03, AT-09.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from orchestrator.config import load_yaml_file
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import ExecutionBackend
from orchestrator.models import (
    CandidateDisposition,
    CandidateRecord,
    IndependentEvaluationRecord,
    RunState,
)
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import materialize_isolated_workspace

EVALUABLE_DISPOSITIONS = frozenset(
    {
        CandidateDisposition.SELECTED_FINAL.value,
        CandidateDisposition.REJECTED_BY_GATE2.value,
        CandidateDisposition.DISCARDED_BY_SELECTOR.value,
    }
)


def apply_patch_file(workdir: Path, patch_path: Path) -> tuple[bool, str]:
    patch_text = patch_path.read_text(encoding="utf-8")
    if not patch_text.strip():
        return True, "empty patch"
    res = subprocess.run(
        ["git", "-C", str(workdir), "apply", "--whitespace=nowarn", str(patch_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return False, res.stderr.strip() or res.stdout.strip()
    return True, "applied"


def apply_hidden_assets(workdir: Path, hidden_eval_dir: Path) -> tuple[bool, str]:
    """Apply Hidden Test assets from a 0700 admin-only directory into an ephemeral eval workdir.

    Supports both:
    - unified diff files (*.patch) applied via `git apply`
    - overlay files under `overlay/` copied relative to workdir root
    """
    if not hidden_eval_dir.exists():
        return False, f"Hidden eval dir missing: {hidden_eval_dir}"

    patches = sorted(hidden_eval_dir.glob("*.patch"))
    for p in patches:
        ok, msg = apply_patch_file(workdir, p)
        if not ok:
            return False, f"Failed applying hidden patch {p.name}: {msg}"

    overlay_dir = hidden_eval_dir / "overlay"
    if overlay_dir.is_dir():
        for src_file in sorted(overlay_dir.rglob("*")):
            if src_file.is_dir():
                continue
            rel = src_file.relative_to(overlay_dir)
            dest = workdir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest)

    return True, "hidden assets applied"


def load_hidden_test_command(hidden_eval_dir: Path) -> str | None:
    """Optionally load custom hidden test command from hidden_eval_dir/eval_config.yaml."""
    cfg_path = hidden_eval_dir / "eval_config.yaml"
    if cfg_path.exists():
        data = load_yaml_file(cfg_path)
        cmd = data.get("hidden_test_command")
        if cmd:
            return str(cmd)
    return None


class IndependentEvaluator:
    """Evaluates COMPLETED_AGENT_PHASE runs against isolated Hidden Tests + full CI harness."""

    def __init__(
        self,
        *,
        db: SwarmDB,
        sync_backup: LedgerSyncBackup,
        backend: ExecutionBackend,
        snapshots_dir: Path,
        nuget_cache_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.sync = sync_backup
        self.backend = backend
        self.snapshots_dir = Path(snapshots_dir)
        self.nuget_cache_dir = nuget_cache_dir
        self.last_temp_dirs_cleaned: list[Path] = []

    def evaluate_run(self, run_id: str) -> list[IndependentEvaluationRecord]:
        run = self.db.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.state != RunState.COMPLETED_AGENT_PHASE.value:
            raise RuntimeError(
                f"IndependentEvaluator requires state COMPLETED_AGENT_PHASE, got {run.state}"
            )

        task = self.db.get_task(run.task_id)
        if task is None:
            raise KeyError(f"Task not found: {run.task_id}")

        snapshot_tar = self.snapshots_dir / f"{task.task_id}.tar"
        hidden_dir = Path(task.hidden_eval_dir)
        profile = load_yaml_file(Path(task.gate1_profile_path))

        candidates = self.db.list_candidates_for_run(run_id)
        targets = [
            c
            for c in candidates
            if c.gate1_passed == 1 and c.disposition in EVALUABLE_DISPOSITIONS
        ]

        results: list[IndependentEvaluationRecord] = []
        extra_paths: list[Path] = []
        selected_verdict = "FAIL"

        for cand in targets:
            existing = self.db.get_independent_evaluation(cand.candidate_id)
            if existing is not None:
                results.append(existing)
                if cand.candidate_id == run.selected_candidate_id:
                    selected_verdict = existing.independent_verdict
                continue

            ev_rec, log_path = self._evaluate_candidate(
                run_id=run_id,
                cand=cand,
                snapshot_tar=snapshot_tar,
                hidden_dir=hidden_dir,
                profile=profile,
            )
            self.db.insert_independent_evaluation(ev_rec)
            results.append(ev_rec)
            extra_paths.append(log_path)
            if cand.candidate_id == run.selected_candidate_id:
                selected_verdict = ev_rec.independent_verdict

        # Update claims/<run_id>.json with independent_verdict (SR-08)
        claim_path = self.sync.ledger_repo_dir / "claims" / f"{run_id}.json"
        if claim_path.exists():
            claim_data = json.loads(claim_path.read_text(encoding="utf-8"))
        else:
            claim_data = {
                "schema_version": "claim-v1",
                "run_id": run_id,
                "task_id": task.task_id,
                "arm": run.arm,
                "experiment_freeze_sha256": run.experiment_freeze_sha256,
                "agent_verdict": run.agent_verdict,
                "agent_evidence_ref": run.agent_evidence_ref,
                "selected_candidate_id": run.selected_candidate_id,
                "selected_patch_sha256": None,
                "metrics": {
                    "wall_time_sec": run.wall_time_sec,
                    "gpu_occupancy_sec": run.gpu_occupancy_sec,
                    "cloud_wait_sec": run.cloud_wait_sec,
                    "local_prompt_tokens": run.local_prompt_tokens,
                    "local_completion_tokens": run.local_completion_tokens,
                    "cloud_prompt_tokens": run.cloud_prompt_tokens,
                    "cloud_completion_tokens": run.cloud_completion_tokens,
                    "retry_count": run.retry_count,
                },
                "unresolved_risks": [],
            }
        claim_data["independent_verdict"] = selected_verdict
        updated_claim = self.sync.write_claim_json(run_id, claim_data)
        extra_paths.append(updated_claim)

        self.sync.commit_state_transition(
            run_id,
            new_state=RunState.EVALUATED.value,
            audit_event={
                "event": "independent_evaluation_completed",
                "run_id": run_id,
                "evaluated_candidates": [r.candidate_id for r in results],
                "selected_independent_verdict": selected_verdict,
            },
            extra_paths=extra_paths,
        )
        return results

    def _evaluate_candidate(
        self,
        *,
        run_id: str,
        cand: CandidateRecord,
        snapshot_tar: Path,
        hidden_dir: Path,
        profile: dict[str, Any],
    ) -> tuple[IndependentEvaluationRecord, Path]:
        patch_abs = self.sync.ledger_repo_dir / cand.patch_path
        patch_bytes = patch_abs.read_bytes()
        actual_sha = hashlib.sha256(patch_bytes).hexdigest()
        if actual_sha != cand.patch_sha256:
            raise RuntimeError(
                f"Patch hash mismatch for {cand.candidate_id}: "
                f"expected {cand.patch_sha256}, found {actual_sha}"
            )

        log_lines: list[str] = [
            f"candidate_id={cand.candidate_id}",
            f"run_id={run_id}",
            f"patch_sha256={actual_sha}",
            f"disposition={cand.disposition}",
        ]
        hidden_passed = 0
        ci_passed = 0

        tmp_root = Path(tempfile.mkdtemp(prefix=f"swarm_eval_{cand.candidate_id}_"))
        try:
            ws = tmp_root / "ws"
            materialize_isolated_workspace(snapshot_tar, ws)

            ok_patch, msg_patch = apply_patch_file(ws, patch_abs)
            log_lines.append(f"apply_candidate_patch: ok={ok_patch} msg={msg_patch}")

            if ok_patch:
                ok_hidden, msg_hidden = apply_hidden_assets(ws, hidden_dir)
                log_lines.append(f"apply_hidden_assets: ok={ok_hidden} msg={msg_hidden}")
            else:
                ok_hidden = False

            if ok_patch and ok_hidden:
                base_env = {str(k): str(v) for k, v in (profile.get("environment") or {}).items()}
                c_opts = profile.get("container_options") or {}
                mem_gib = float(c_opts.get("memory_limit_gib", 6.0))
                network = str(c_opts.get("network", "none"))

                # 1. Run Hidden Test command (from eval_config.yaml or CI test step)
                hidden_cmd = load_hidden_test_command(hidden_dir)
                if hidden_cmd:
                    h_res = self.backend.run_command(
                        workdir=ws,
                        command=hidden_cmd,
                        env=base_env,
                        memory_limit_gib=mem_gib,
                        network=network,
                        nuget_cache_dir=self.nuget_cache_dir,
                    )
                    hidden_passed = 1 if h_res.exit_code == 0 else 0
                    log_lines.append(
                        f"hidden_test_cmd: exit={h_res.exit_code} dur={h_res.duration_sec}s"
                    )
                    if h_res.stderr:
                        log_lines.append(f"hidden_stderr: {h_res.stderr[-1000:]}")
                else:
                    # If no separate hidden_test_command, hidden tests execute inside CI harness
                    hidden_passed = 1

                # 2. Run full CI harness steps
                steps = profile.get("steps")
                if not isinstance(steps, list) or len(steps) == 0:
                    all_ci_ok = False
                    if not hidden_cmd:
                        hidden_passed = 0
                    log_lines.append("ci_steps: FAIL (empty steps in CI profile)")
                else:
                    all_ci_ok = True
                    for step in steps:
                        s_env = dict(base_env)
                        for k, v in (step.get("env") or {}).items():
                            s_env[str(k)] = str(v)
                        s_res = self.backend.run_command(
                            workdir=ws,
                            command=str(step["command"]),
                            env=s_env,
                            memory_limit_gib=mem_gib,
                            network=network,
                            nuget_cache_dir=self.nuget_cache_dir,
                        )
                        log_lines.append(
                            f"ci_step[{step['name']}]: exit={s_res.exit_code} dur={s_res.duration_sec}s"
                        )
                        if s_res.exit_code != 0:
                            all_ci_ok = False
                            if not hidden_cmd:
                                hidden_passed = 0
                            break
                ci_passed = 1 if all_ci_ok else 0
        finally:
            # AT-03: Ephemeral evaluation workspace MUST be completely deleted immediately
            shutil.rmtree(tmp_root, ignore_errors=False)
            self.last_temp_dirs_cleaned.append(tmp_root)

        verdict = "PASS" if (hidden_passed == 1 and ci_passed == 1) else "FAIL"
        log_rel = f"audit/eval_{cand.candidate_id}.log"
        log_abs = self.sync.ledger_repo_dir / log_rel
        log_abs.parent.mkdir(parents=True, exist_ok=True)
        log_abs.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        record = IndependentEvaluationRecord(
            candidate_id=cand.candidate_id,
            run_id=run_id,
            evaluated_patch_sha256=actual_sha,
            hidden_tests_passed=hidden_passed,
            ci_full_harness_passed=ci_passed,
            spec_coverage_score=None,
            minimality_score=None,
            root_cause_score=None,
            independent_verdict=verdict,
            evaluator_log_path=log_rel,
            evaluated_at=utc_now_iso(),
        )
        return record, log_abs


def export_blind_rubric_sheet(db: SwarmDB, output_json: Path) -> list[dict[str, Any]]:
    """Export anonymized candidate list (hiding arm G1..G4) for blind rubric scoring."""
    items: list[dict[str, Any]] = []
    for idx, ev in enumerate(db.list_independent_evaluations(), start=1):
        cand = db.get_candidate(ev.candidate_id)
        if cand is None:
            continue
        blind_id = hashlib.sha256(f"blind:{cand.candidate_id}".encode()).hexdigest()[:12]
        items.append(
            {
                "blind_id": f"BLIND-{idx:03d}-{blind_id}",
                "candidate_id_sealed": cand.candidate_id,
                "patch_path": cand.patch_path,
                "independent_verdict": ev.independent_verdict,
                "spec_coverage_score": ev.spec_coverage_score,
                "minimality_score": ev.minimality_score,
                "root_cause_score": ev.root_cause_score,
            }
        )
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return items


def record_rubric_scores(
    db: SwarmDB,
    candidate_id: str,
    *,
    spec_coverage_score: int,
    minimality_score: int,
    root_cause_score: int,
) -> None:
    """Record blind rubric scores (0..3 each) onto an existing independent_evaluations row."""
    with db.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE independent_evaluations
            SET spec_coverage_score = ?, minimality_score = ?, root_cause_score = ?
            WHERE candidate_id = ?
            """,
            (spec_coverage_score, minimality_score, root_cause_score, candidate_id),
        )
        if cur.rowcount != 1:
            raise KeyError(f"Independent evaluation not found for candidate: {candidate_id}")
