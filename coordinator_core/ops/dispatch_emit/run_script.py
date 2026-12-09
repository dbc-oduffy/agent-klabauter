"""Resolver for the workflow script a run actually ran, read from the run's record.

A resumed run executes `resume-script.workflow.mjs` under its record dir; every other run executes
`scratch/warp/<run>.workflow.mjs`. A commit or land leg asks `run_script_path` instead of building either path.
"""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

#: The resume script's file name under the run's record dir (`halt_resume_build.COMPOSED_SCRIPT_FILE`).
RESUME_SCRIPT_FILE = "resume-script.workflow.mjs"


def run_script_path(root, run_id: str) -> str:
    """Repo-relative POSIX path of the script `run_id` ran: `<record dir>/resume-script.workflow.mjs` when that
    file exists in the run's record dir, else `scratch/warp/<run_id>.workflow.mjs` (never probed for existence).
    Raises ValueError on an unsafe `run_id`."""
    root = Path(root)
    resume = record_dir(root, run_id) / RESUME_SCRIPT_FILE
    if resume.is_file():
        return resume.relative_to(root).as_posix()
    return f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs"


def recorded_script_path(root, run_id, fallback) -> object:
    """The repo-relative script a commit or land leg reads: the run's resume script when its record dir holds
    one and the newest fire record of the run that names a script (`fire_records_for_run` is newest first) ran that same script, else `fallback` (the caller's `script_path`)
    unchanged. Never probes a second path."""
    if not isinstance(run_id, str) or not run_id:
        return fallback
    try:
        resolved = run_script_path(root, run_id)
    except ValueError:
        return fallback
    if not resolved.endswith(f"/{RESUME_SCRIPT_FILE}"):
        return fallback
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run

    for _, record in fire_records_for_run(Path(root), run_id):
        script = record.get("script_path")
        if isinstance(script, str) and script:
            return resolved if script.replace("\\", "/").rsplit("/", 1)[-1] == RESUME_SCRIPT_FILE else fallback
    return resolved
