"""CG-05 tests: Hidden evaluation strictness (H1-H4), blind rubric isolation (H5), CLI & sweep (H6)."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import yaml

from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import (
    EVAL_TEMP_PREFIX,
    EvaluationConfigError,
    EvaluationError,
    EvaluationFailureCategory,
    IndependentEvaluator,
    apply_hidden_assets,
    default_blind_key_path,
    export_blind_rubric_sheet,
    import_blind_rubric_scores,
)
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.main import cli_main
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    Gate2Decision,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.hidden_preflight import run_hidden_preflight
from scripts.snapshot_builder import build_stripped_tarball


def _make_patch(base_repo: Path, new_solver_text: str) -> str:
    tmp = tempfile.TemporaryDirectory()
    try:
        ws = Path(tmp.name) / "ws"
        subprocess.run(
            ["git", "clone", str(base_repo), str(ws)], check=True, capture_output=True
        )
        (ws / "src" / "Solver.cs").write_text(new_solver_text, encoding="utf-8")
        return subprocess.run(
            ["git", "-C", str(ws), "diff", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    finally:
        tmp.cleanup()


class TestCG05EvaluatorBlindAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()

        # Build dummy base repo
        self.src_repo = self.base / "src_repo"
        self.src_repo.mkdir()
        (self.src_repo / "src").mkdir()
        (self.src_repo / "src" / "Solver.cs").write_text("VALUE=0\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.src_repo), "init", "-b", "main"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.src_repo), "config", "user.name", "t"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.src_repo), "config", "user.email", "t@localhost"],
            check=True,
        )
        subprocess.run(["git", "-C", str(self.src_repo), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(self.src_repo), "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )

        self.snaps = self.base / "snapshots"
        self.tar_path = build_stripped_tarball(
            self.src_repo, "HEAD", self.snaps / "DUMMY-01.tar"
        )

        self.hidden_dir = self.base / "hidden_assets" / "DUMMY-01"
        (self.hidden_dir / "overlay" / "tests").mkdir(parents=True)
        (self.hidden_dir / "overlay" / "tests" / "hidden_check.sh").write_text(
            "#!/usr/bin/env bash\ngrep -qx 'VALUE=42' src/Solver.cs\n",
            encoding="utf-8",
        )
        (self.hidden_dir / "eval_config.yaml").write_text(
            yaml.safe_dump({"hidden_test_command": "bash tests/hidden_check.sh"}),
            encoding="utf-8",
        )

        self.profile_path = self.base / "ci.yaml"
        self.profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": "DUMMY-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {
                            "name": "Dummy public CI",
                            "command": "grep -q 'VALUE=' src/Solver.cs",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        self.patch_good = _make_patch(self.src_repo, "VALUE=42\n")
        self.patch_bad = _make_patch(self.src_repo, "VALUE=99\n")
        self.eval_temp_root = self.base / "eval_tmp"
        self.eval_temp_root.mkdir()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_task_and_run(
        self,
        *,
        run_id: str,
        cand_id: str,
        patch_text: str,
        hidden_dir: Path | None = None,
        profile_path: Path | None = None,
        arm: str = Arm.G1_SINGLE_NO_CLOUD.value,
    ) -> None:
        self.db.upsert_task(
            TaskRecord(
                task_id="DUMMY-01",
                split="evaluation",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.base / "spec.md"),
                gate1_profile_path=str(profile_path or self.profile_path),
                hidden_eval_dir=str(hidden_dir or self.hidden_dir),
            )
        )
        rel = f"patches/{cand_id}.patch"
        abs_p = self.sync.ledger_repo_dir / rel
        abs_p.parent.mkdir(parents=True, exist_ok=True)
        abs_p.write_text(patch_text, encoding="utf-8")
        sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()

        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="e" * 64,
                task_id="DUMMY-01",
                arm=arm,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id=cand_id,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id=cand_id,
                run_id=run_id,
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path=rel,
                patch_sha256=sha,
                gate1_passed=1,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=50.0,
                gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )
        self.sync.commit_ledger(f"seed {run_id}")

    # --- H1: Empty hidden dir & zero discovered tests ---

    def test_h1_empty_hidden_dir_is_not_success(self) -> None:
        empty_hidden = self.base / "empty_hidden"
        empty_hidden.mkdir()
        (empty_hidden / "eval_config.yaml").write_text(
            yaml.safe_dump({"hidden_test_command": "true"}),
            encoding="utf-8",
        )

        # Direct apply_hidden_assets must return False (NOT_RUN), not True
        ws = self.base / "ws_empty_check"
        ws.mkdir()
        ok, msg = apply_hidden_assets(ws, empty_hidden)
        self.assertFalse(ok)
        self.assertIn("NOT_RUN", msg)

        # Full evaluate_run must raise EvaluationError (NOT_RUN) and NOT mark PASS or EVALUATED
        self._seed_task_and_run(
            run_id="run-empty-hidden",
            cand_id="cand-empty-hidden",
            patch_text=self.patch_good,
            hidden_dir=empty_hidden,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationError) as ctx:
            evaluator.evaluate_run("run-empty-hidden")
        self.assertEqual(ctx.exception.status, "NOT_RUN")
        self.assertEqual(
            ctx.exception.failure_category,
            EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
        )
        self.assertIsNone(self.db.get_independent_evaluation("cand-empty-hidden"))
        self.assertEqual(
            self.db.get_run("run-empty-hidden").state,
            RunState.COMPLETED_AGENT_PHASE.value,
        )

    def test_h1_zero_tests_discovered_is_not_pass(self) -> None:
        zero_hidden = self.base / "zero_tests_hidden"
        (zero_hidden / "overlay" / "tests").mkdir(parents=True)
        (zero_hidden / "overlay" / "tests" / "zero_tests.sh").write_text(
            "#!/usr/bin/env bash\necho 'No test is available in dummy.dll'\nexit 0\n",
            encoding="utf-8",
        )
        (zero_hidden / "eval_config.yaml").write_text(
            yaml.safe_dump({"hidden_test_command": "bash tests/zero_tests.sh"}),
            encoding="utf-8",
        )
        self._seed_task_and_run(
            run_id="run-zero-tests",
            cand_id="cand-zero-tests",
            patch_text=self.patch_good,
            hidden_dir=zero_hidden,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationError) as ctx:
            evaluator.evaluate_run("run-zero-tests")
        self.assertEqual(ctx.exception.status, "NOT_RUN")
        self.assertEqual(
            ctx.exception.failure_category, EvaluationFailureCategory.NOT_RUN
        )
        self.assertIsNone(self.db.get_independent_evaluation("cand-zero-tests"))

    # --- H2: Missing hidden_cmd or empty CI steps ---

    def test_h2_missing_hidden_cmd_is_config_error_not_pass(self) -> None:
        no_cmd_hidden = self.base / "no_cmd_hidden"
        (no_cmd_hidden / "overlay" / "tests").mkdir(parents=True)
        (no_cmd_hidden / "overlay" / "tests" / "hidden_check.sh").write_text(
            "#!/usr/bin/env bash\ngrep -qx 'VALUE=42' src/Solver.cs\n",
            encoding="utf-8",
        )
        # Intentionally omit eval_config.yaml (no hidden_test_command)
        self._seed_task_and_run(
            run_id="run-no-cmd",
            cand_id="cand-no-cmd",
            patch_text=self.patch_good,
            hidden_dir=no_cmd_hidden,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationConfigError) as ctx:
            evaluator.evaluate_run("run-no-cmd")
        self.assertEqual(
            ctx.exception.failure_category, EvaluationFailureCategory.CONFIG_ERROR
        )
        self.assertIsNone(self.db.get_independent_evaluation("cand-no-cmd"))

    def test_h2_empty_ci_steps_is_config_error(self) -> None:
        empty_ci = self.base / "empty_ci.yaml"
        empty_ci.write_text(
            yaml.safe_dump(
                {
                    "task_id": "DUMMY-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [],
                }
            ),
            encoding="utf-8",
        )
        self._seed_task_and_run(
            run_id="run-empty-ci",
            cand_id="cand-empty-ci",
            patch_text=self.patch_good,
            profile_path=empty_ci,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationConfigError) as ctx:
            evaluator.evaluate_run("run-empty-ci")
        self.assertEqual(
            ctx.exception.failure_category, EvaluationFailureCategory.CONFIG_ERROR
        )
        self.assertIsNone(self.db.get_independent_evaluation("cand-empty-ci"))

    # --- H3: Failure classification separation ---

    def test_h3_environment_failure_not_mixed_into_candidate_quality_fail(self) -> None:
        self._seed_task_and_run(
            run_id="run-env-oom",
            cand_id="cand-env-oom",
            patch_text=self.patch_good,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(
                simulated_oom_command_substring="hidden_check.sh"
            ),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationError) as ctx:
            evaluator.evaluate_run("run-env-oom")
        self.assertEqual(
            ctx.exception.failure_category,
            EvaluationFailureCategory.ENVIRONMENT_FAILURE,
        )
        # Must NOT be recorded as a candidate quality FAIL in independent_evaluations
        self.assertIsNone(self.db.get_independent_evaluation("cand-env-oom"))
        # Must be recorded in candidate eval log & audit jsonl
        log_text = (
            self.sync.ledger_repo_dir / "audit" / "eval_cand-env-oom.log"
        ).read_text(encoding="utf-8")
        self.assertIn("failure_category=ENVIRONMENT_FAILURE", log_text)
        audit_text = (
            self.sync.ledger_repo_dir / "audit" / "run-env-oom.jsonl"
        ).read_text(encoding="utf-8")
        self.assertIn("ENVIRONMENT_FAILURE", audit_text)

    def test_h3_hidden_patch_apply_failure_classified_separately(self) -> None:
        bad_patch_hidden = self.base / "bad_patch_hidden"
        bad_patch_hidden.mkdir()
        (bad_patch_hidden / "01_broken.patch").write_text(
            "--- a/nonexistent.txt\n+++ b/nonexistent.txt\n@@ -1 +1 @@\n-old\n+new\n",
            encoding="utf-8",
        )
        (bad_patch_hidden / "eval_config.yaml").write_text(
            yaml.safe_dump({"hidden_test_command": "true"}),
            encoding="utf-8",
        )
        self._seed_task_and_run(
            run_id="run-hidden-apply-fail",
            cand_id="cand-hidden-apply-fail",
            patch_text=self.patch_good,
            hidden_dir=bad_patch_hidden,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        with self.assertRaises(EvaluationError) as ctx:
            evaluator.evaluate_run("run-hidden-apply-fail")
        self.assertEqual(
            ctx.exception.failure_category,
            EvaluationFailureCategory.HIDDEN_APPLY_FAILURE,
        )
        self.assertIsNone(self.db.get_independent_evaluation("cand-hidden-apply-fail"))

    def test_h3_candidate_quality_fail_recorded_explicitly(self) -> None:
        self._seed_task_and_run(
            run_id="run-quality-fail",
            cand_id="cand-quality-fail",
            patch_text=self.patch_bad,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        recs = evaluator.evaluate_run("run-quality-fail")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].independent_verdict, "FAIL")
        log_text = (
            self.sync.ledger_repo_dir / "audit" / "eval_cand-quality-fail.log"
        ).read_text(encoding="utf-8")
        self.assertIn("failure_category=CANDIDATE_QUALITY_FAIL", log_text)

    # --- H4: Preflight strict refutation classification ---

    def test_h4_preflight_build_error_and_env_error_not_counted_as_refutation(
        self,
    ) -> None:
        fix_patch_file = self.base / "known_fix.patch"
        fix_patch_file.write_text(self.patch_good, encoding="utf-8")

        # Simulated build error (e.g. C# compiler error CS0103 + Build FAILED)
        build_err_res = run_hidden_preflight(
            task_id="DUMMY-01",
            snapshot_tar=self.tar_path,
            hidden_eval_dir=self.hidden_dir,
            known_fix_patch=fix_patch_file,
            test_command="echo 'Solver.cs(1,1): error CS0103: Build FAILED.' >&2; exit 1",
        )
        self.assertFalse(build_err_res.passed)
        self.assertFalse(build_err_res.unpatched_failed_as_expected)
        self.assertTrue(build_err_res.evaluation_error)
        self.assertEqual(build_err_res.unpatched_classification, "BUILD_ERROR")

        # Simulated OOMKill environment error on unpatched base
        oom_res = run_hidden_preflight(
            task_id="DUMMY-01",
            snapshot_tar=self.tar_path,
            hidden_eval_dir=self.hidden_dir,
            known_fix_patch=fix_patch_file,
            test_command="bash tests/hidden_check.sh",
            backend=LocalSubprocessBackend(
                simulated_oom_command_substring="hidden_check.sh"
            ),
        )
        self.assertFalse(oom_res.passed)
        self.assertFalse(oom_res.unpatched_failed_as_expected)
        self.assertTrue(oom_res.evaluation_error)
        self.assertEqual(oom_res.unpatched_classification, "ENVIRONMENT_ERROR")

    # --- H5: Blind rubric sheet contains zero identifying info ---

    def test_h5_blind_sheet_excludes_arm_sealed_id_patch_path_and_verdict(self) -> None:
        self._seed_task_and_run(
            run_id="run-blind-g4",
            cand_id="cand-G4_MULTI_WITH_CLOUD-01",
            patch_text=self.patch_good,
            arm=Arm.G4_MULTI_WITH_CLOUD.value,
        )
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
            eval_temp_root=self.eval_temp_root,
        )
        evaluator.evaluate_run("run-blind-g4")

        sheet_path = self.base / "scorer_out" / "blind_sheet.json"
        key_path = self.base / "admin_only" / "blind_key.json"
        items = export_blind_rubric_sheet(
            self.db, sheet_path, key_output_json=key_path
        )
        self.assertEqual(len(items), 1)
        self.assertTrue(key_path.exists())

        raw_sheet = sheet_path.read_text(encoding="utf-8")
        # Must NOT contain sealed id, patch_path, independent_verdict, arm, or candidate_id
        for forbidden in (
            "candidate_id_sealed",
            "candidate_id",
            "patch_path",
            "independent_verdict",
            "G4_MULTI_WITH_CLOUD",
            "cand-G4_MULTI_WITH_CLOUD-01",
            "PASS",
            "FAIL",
        ):
            self.assertNotIn(forbidden, raw_sheet)

        self.assertEqual(
            set(items[0].keys()),
            {
                "blind_id",
                "spec_coverage_score",
                "minimality_score",
                "root_cause_score",
            },
        )
        self.assertTrue(items[0]["blind_id"].startswith("BLIND-"))

        # Default separate key path also works when key_output_json is omitted
        sheet2 = self.base / "scorer_out2" / "sheet2.json"
        export_blind_rubric_sheet(self.db, sheet2)
        self.assertTrue(default_blind_key_path(sheet2).exists())

        # Round-trip rubric collection using separate key file
        items[0]["spec_coverage_score"] = 3
        items[0]["minimality_score"] = 2
        items[0]["root_cause_score"] = 3
        scored_path = self.base / "scorer_out" / "blind_sheet_scored.json"
        scored_path.write_text(json.dumps(items, indent=2), encoding="utf-8")
        count = import_blind_rubric_scores(self.db, scored_path, key_path)
        self.assertEqual(count, 1)
        ev = self.db.get_independent_evaluation("cand-G4_MULTI_WITH_CLOUD-01")
        self.assertEqual(ev.spec_coverage_score, 3)
        self.assertEqual(ev.minimality_score, 2)
        self.assertEqual(ev.root_cause_score, 3)

    # --- H6 & Normal case: Stale temp sweep + CLI evaluate & rubric collection ---

    def test_h6_stale_temp_sweep_and_cli_evaluate_and_rubric_flow(self) -> None:
        self._seed_task_and_run(
            run_id="run-cli-ok",
            cand_id="cand-cli-ok",
            patch_text=self.patch_good,
        )

        # Simulate a leftover temp dir from a prior SIGKILL where finally never ran
        stale_dir = self.eval_temp_root / f"{EVAL_TEMP_PREFIX}stale_prior_crash_123"
        (stale_dir / "ws").mkdir(parents=True)
        (stale_dir / "ws" / "leaked_hidden.txt").write_text("secret", encoding="utf-8")
        self.assertTrue(stale_dir.exists())

        # Write minimal freeze & node_paths configs pointing to our temp fixture
        freeze_cfg_path = self.base / "freeze.yaml"
        freeze_cfg_path.write_text(
            yaml.safe_dump(
                {
                    "freeze_version": "test-1",
                    "execution_mode": "MODE_A_EVO",
                    "arms_enabled": ["G1_SINGLE_NO_CLOUD"],
                    "budgets": {
                        "container_memory_limit_gib": 6.0,
                        "strata_host_ram_limit_gib": 30.0,
                    },
                    "cloud_review": {"require_exact_patch_sha256": True},
                }
            ),
            encoding="utf-8",
        )
        node_paths_path = self.base / "node_paths.yaml"
        node_paths_path.write_text(
            yaml.safe_dump(
                {
                    "control_plane": {
                        "db_path": str(self.base / "state" / "swarm.db"),
                        "ledger_repo_dir": str(self.base / "ledger_repo"),
                        "protected_paths_file": str(self.base / "protected.txt"),
                    },
                    "compute_plane_mode_a": {
                        "snapshots_dir": str(self.snaps),
                        "workdirs_root": str(self.base / "workdirs"),
                    },
                    "gateway_and_backup": {},
                }
            ),
            encoding="utf-8",
        )

        blind_sheet = self.base / "cli_blind_sheet.json"
        blind_key = self.base / "cli_admin_key.json"

        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            rc = cli_main(
                [
                    "--freeze-config",
                    str(freeze_cfg_path),
                    "--node-paths",
                    str(node_paths_path),
                    "evaluate",
                    "--backend",
                    "local-subprocess",
                    "--eval-temp-root",
                    str(self.eval_temp_root),
                    "--export-blind-sheet",
                    str(blind_sheet),
                    "--blind-key-output",
                    str(blind_key),
                ]
            )
        self.assertEqual(rc, 0)
        out_data = json.loads(stdout_buf.getvalue())
        self.assertEqual(out_data["evaluated_runs"], ["run-cli-ok"])
        self.assertEqual(out_data["evaluated_candidates"], ["cand-cli-ok"])

        # Stale temp dir was reclaimed on startup without relying on finally
        self.assertFalse(stale_dir.exists())

        # Normal case verification: run evaluated and candidate PASSED
        self.assertEqual(self.db.get_run("run-cli-ok").state, RunState.EVALUATED.value)
        ev = self.db.get_independent_evaluation("cand-cli-ok")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.independent_verdict, "PASS")
        self.assertEqual(ev.hidden_tests_passed, 1)
        self.assertEqual(ev.ci_full_harness_passed, 1)

        # Collect rubric scores via CLI record-rubric
        sheet_data = json.loads(blind_sheet.read_text(encoding="utf-8"))
        self.assertEqual(len(sheet_data), 1)
        sheet_data[0]["spec_coverage_score"] = 3
        sheet_data[0]["minimality_score"] = 3
        sheet_data[0]["root_cause_score"] = 3
        blind_sheet.write_text(json.dumps(sheet_data, indent=2), encoding="utf-8")

        rec_buf = io.StringIO()
        with redirect_stdout(rec_buf):
            rc2 = cli_main(
                [
                    "--freeze-config",
                    str(freeze_cfg_path),
                    "--node-paths",
                    str(node_paths_path),
                    "record-rubric",
                    "--scored-sheet",
                    str(blind_sheet),
                    "--key-file",
                    str(blind_key),
                ]
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(rec_buf.getvalue())["recorded_count"], 1)
        ev_after = self.db.get_independent_evaluation("cand-cli-ok")
        self.assertEqual(ev_after.spec_coverage_score, 3)
        self.assertEqual(ev_after.minimality_score, 3)
        self.assertEqual(ev_after.root_cause_score, 3)


if __name__ == "__main__":
    unittest.main()
