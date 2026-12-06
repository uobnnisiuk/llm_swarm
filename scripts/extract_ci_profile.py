#!/usr/bin/env python3
"""Extract Gate 1 CI profile YAML from a repository's .github/workflows/ci.yml.

Used to deterministically verify CAL-01 / CAL-02 profiles or generate Stage B
profiles without manual transcription errors. Read-only with respect to target repo.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml


def read_file_from_git_or_dir(source: Path, rel_path: str, ref: str | None) -> str:
    if ref:
        res = subprocess.run(
            ["git", "-C", str(source), "show", f"{ref}:{rel_path}"],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout
    return (source / rel_path).read_text(encoding="utf-8")


def build_profile(
    task_id: str,
    ci_yaml_text: str,
    global_json_text: str | None = None,
    source_workflow: str = ".github/workflows/ci.yml",
    msbuild_max_cpu: int = 2,
    memory_limit_gib: float = 6.0,
) -> dict[str, Any]:
    ci_data = yaml.safe_load(ci_yaml_text)
    jobs = ci_data.get("jobs", {})
    if not jobs:
        raise ValueError("No jobs found in workflow YAML")

    # Select 'test' job if present, else first job
    job = jobs.get("test") or next(iter(jobs.values()))
    raw_steps = job.get("steps", [])

    sdk_version = "8.0.100"
    if global_json_text:
        gj = json.loads(global_json_text)
        sdk_version = gj.get("sdk", {}).get("version", sdk_version)

    extracted_steps: list[dict[str, Any]] = []
    for step in raw_steps:
        run_cmd = step.get("run")
        if not run_cmd:
            continue
        name = step.get("name", "unnamed-step")
        step_env = step.get("env") or {}
        lines = [ln.strip() for ln in str(run_cmd).splitlines() if ln.strip()]
        for idx, line in enumerate(lines):
            step_name = name if len(lines) == 1 else f"{name} ({idx + 1})"
            entry: dict[str, Any] = {"name": step_name}
            if line == "dotnet restore FootprintSim.sln":
                entry["name"] = "Restore (offline cache)"
                entry["command"] = (
                    "dotnet restore FootprintSim.sln "
                    "--source /nuget_cache --ignore-failed-sources"
                )
                entry["ci_original_command"] = line
            elif line == "dotnet build FootprintSim.sln --no-restore -c Release":
                entry["command"] = f"{line} -m:{msbuild_max_cpu}"
                entry["ci_original_command"] = line
            else:
                entry["command"] = line
            if step_env:
                entry["env"] = {str(k): str(v) for k, v in step_env.items()}
            extracted_steps.append(entry)

    return {
        "task_id": task_id,
        "source_workflow": source_workflow,
        "dotnet_sdk_version": sdk_version,
        "environment": {
            "PYTHONDONTWRITEBYTECODE": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
            "MSBUILDDISABLENODEREUSE": "1",
            "NUGET_PACKAGES": "/nuget_cache",
        },
        "container_options": {
            "network": "none",
            "memory_limit_gib": memory_limit_gib,
            "memory_swap_gib": memory_limit_gib,
            "nuget_cache_readonly": True,
        },
        "steps": extracted_steps,
        "cleanup_after_run": ["results"],
        "build_artifact_dirs": ["bin", "obj"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract Gate 1 CI profile YAML.")
    parser.add_argument("--source", required=True, type=Path, help="Git repo or directory")
    parser.add_argument("--ref", default=None, help="Optional git commit/ref (read-only)")
    parser.add_argument("--task-id", required=True, help="Task ID (e.g., CAL-01)")
    parser.add_argument("--workflow", default=".github/workflows/ci.yml")
    parser.add_argument("--output", type=Path, default=None, help="Output YAML path")
    args = parser.parse_args(argv)

    ci_text = read_file_from_git_or_dir(args.source, args.workflow, args.ref)
    try:
        global_text = read_file_from_git_or_dir(args.source, "global.json", args.ref)
    except Exception:
        global_text = None

    profile = build_profile(
        task_id=args.task_id,
        ci_yaml_text=ci_text,
        global_json_text=global_text,
        source_workflow=args.workflow,
    )
    rendered = yaml.safe_dump(profile, sort_keys=False, allow_unicode=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
