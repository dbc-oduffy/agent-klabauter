"""coordinator_core.ops.dispatch_emit.halt_pauses -- the unresolved halted runs, listed and resumable by run id.

`open_pauses(root)` lists every run whose `halted.json` status is `halted`; `render_pauses` is the block the
SessionStart and Stop legs print; `resume_command_for` is the one command that resumes a run. Ops:
`dispatch.paused_runs` (read) and `dispatch.resume_paused {run_id}`, which composes the run's resume script
and returns its path for the EM to launch.

Negative-spec:
  - `dispatch.resume_paused` never launches a workflow and never rewrites the marker's status.
  - A run whose marker is unreadable is listed (kind `unreadable-halt-record`), never dropped: a corrupt
    marker must keep surfacing.
  - Not `coordinator_core.warm.paused_runs`, the publish-swap paused-workflow store.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halt_resume_build, halted_run, halted_withheld_index
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

PAUSED_RUNS_OP = "dispatch.paused_runs"
RESUME_PAUSED_OP = "dispatch.resume_paused"
HEADER = "PAUSED RUNS (resume each):"
UNREADABLE_KIND = "unreadable-halt-record"
UNKNOWN_KIND = "unknown"


class Pause(NamedTuple):
    """One unresolved halted run: its resume command is the stamped one, else `resume_command_for(run_id)`."""

    run_id: str
    halt_kind: str
    sizing_rel: Optional[str]
    resume_command: str
    halted_at: str


def resume_command_for(run_id: str) -> str:
    """The single command that resumes the halted run `run_id` (composes the script; the EM launches it)."""
    return f"coordinator-invoke {RESUME_PAUSED_OP} '{json.dumps({'run_id': run_id}, separators=(',', ':'))}'"


def repair_hint_for(run_id: str) -> str:
    """The line listed for a run whose halt marker is unreadable: resume refuses until the marker is repaired."""
    return f"halt marker unreadable: repair or remove {RECORD_DIR_ROOT}/{run_id}/{halted_run.HALTED_FILE}, then resume"


def _iso(at_ns: int) -> str:
    if not at_ns:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at_ns / 1_000_000_000))


def _pause_of(root: Path, run_id: str, entry) -> Optional[Pause]:
    rd = root / RECORD_DIR_ROOT / run_id
    at_ns = getattr(entry, "at_ns", 0)
    if not at_ns:
        try:
            at_ns = (rd / halted_run.HALTED_FILE).stat().st_mtime_ns
        except OSError:
            at_ns = 0
    halted_at = _iso(at_ns)
    try:
        marker = halted_run.read_strict(rd)
    except ValueError:
        return Pause(run_id, UNREADABLE_KIND, getattr(entry, "sizing_rel", None), repair_hint_for(run_id), halted_at)
    if marker is None or marker.get("status") != STATUS_HALTED:
        return None
    kind = marker.get("halted")
    sizing = marker.get("sizing_rel") or getattr(entry, "sizing_rel", None)
    stamped = marker.get("resume_command")
    command = stamped if isinstance(stamped, str) and stamped else resume_command_for(run_id)
    return Pause(
        run_id,
        kind if isinstance(kind, str) and kind else UNKNOWN_KIND,
        sizing if isinstance(sizing, str) and sizing else None,
        command,
        halted_at,
    )


def _snapshot_halted(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            snap = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(snap, dict) and snap.get("status") == STATUS_HALTED


def _snapshot_halted_runs(base: Path) -> set:
    """Run ids whose bound-run halt snapshot says `halted`.

    invariant: the withheld index drops a halt with no withheld path and no staged footprint, which is
    most halts; `halted_run._write` writes the snapshot for every marker, so this listing is the one that
    cannot miss a halt written since the snapshot index existed."""
    root = os.path.join(os.fspath(base), halted_run.LOOKUP_INDEX_DIR)
    suffix = halted_run.BOUND_HALT_SUFFIX
    found: set = set()
    try:
        groups = [g for g in os.listdir(root) if g.endswith(halted_run.BOUND_DIR_SUFFIX)]
    except OSError:
        return found
    for group in groups:
        try:
            names = os.listdir(os.path.join(root, group))
        except OSError:
            continue
        for name in names:
            if name.endswith(suffix) and _snapshot_halted(os.path.join(root, group, name)):
                found.add(name[: -len(suffix)])
    return found


def open_pauses(root) -> list[Pause]:
    """Every run under `root` whose marker status is `halted`, oldest first. Candidates are the withheld
    index plus the halt snapshots; the marker decides. A run id that is not a safe path segment is skipped."""
    base = Path(root)
    candidates = dict(halted_withheld_index.entries(base))
    for run_id in _snapshot_halted_runs(base):
        candidates.setdefault(run_id, None)
    found = []
    for run_id, entry in candidates.items():
        if not safe_id(run_id):
            continue
        pause = _pause_of(base, run_id, entry)
        if pause is not None:
            found.append(pause)
    return sorted(found, key=lambda p: (p.halted_at, p.run_id))


def render_pauses(rows) -> str:
    """The `PAUSED RUNS (resume each):` block, one `<run_id> [<halt_kind>] <resume_command>` line per run;
    empty string when there are none."""
    rows = list(rows)
    if not rows:
        return ""
    return "\n".join([HEADER, *(f"{r.run_id} [{r.halt_kind}] {r.resume_command}" for r in rows)])


def _err(message: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": message}


def _root_of(repo_root) -> Path:
    base = Path(repo_root)
    # trap: the op's `common_dir` scope hands the handler `<repo>/.git`; run records live under the worktree root.
    return base.parent if base.name == ".git" else base


def paused_runs(root) -> dict:
    """`{exit_code, applied: false, count, pauses: [{run_id, halt_kind, sizing_rel, resume_command, halted_at}]}`."""
    rows = open_pauses(root)
    return {"exit_code": 0, "applied": False, "count": len(rows), "pauses": [r._asdict() for r in rows]}


def resume_paused(params: dict, root) -> dict:
    """Resolve the halted run `params["run_id"]` and return `{run_id, script_path, fire_args}` naming its composed
    `resume-script.workflow.mjs` and the launch args (`repoRoot`, and `runToken` once the run holds a live
    escrowed token, carried or minted here so the resumed commit stage runs); a typed refusal (`exit_code` 1,
    `error`) when the run is not halted or the script cannot be composed."""
    base = Path(root)
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _err(f"{RESUME_PAUSED_OP}: run_id {run_id!r} is not a single safe path segment")
    try:
        marker = halted_run.read_strict(record_dir(base, run_id))
    except ValueError as exc:
        return _err(f"{RESUME_PAUSED_OP}: {UNREADABLE_KIND}: {exc}")
    sizing = marker.get("sizing_rel") if marker else None
    if marker is None or marker.get("status") != STATUS_HALTED:
        return _err(f"{RESUME_PAUSED_OP}: run {run_id} has no halted marker (already resumed, landed or superseded)")
    if not isinstance(sizing, str) or not sizing:
        return _err(f"{RESUME_PAUSED_OP}: run {run_id}'s halted marker names no sizing")
    if halted_run.halted_run_named(base, run_id, sizing) != run_id:
        return _err(f"{RESUME_PAUSED_OP}: run {run_id} is not halted")
    text, reason = halt_resume_build.recompose_script(base, run_id)
    if text is None:
        return _err(f"{RESUME_PAUSED_OP}: cannot compose the resume script for {run_id}: {reason}")
    script = record_dir(base, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE
    if not script.is_file():
        return _err(f"{RESUME_PAUSED_OP}: composed the script for {run_id} but {script.name} is not on disk")
    fire_args = {"repoRoot": base.as_posix()}
    token = _carried_token(base, run_id, sizing)
    if token:
        fire_args["runToken"] = token
    return {"exit_code": 0, "applied": False, "run_id": run_id, "script_path": str(script), "fire_args": fire_args}


def _carried_token(base: Path, run_id: str, sizing_rel: str) -> Optional[str]:
    """The run's live escrowed token, else one minted (carrying the prior record's digests) and escrowed;
    None when no token can be written, which leaves the resumed run to refuse its commit stage.

    Trap: the composed script reads its token only from `args.runToken`, so the caller must launch it with
    the returned `fire_args`; the escrow alone never reaches it."""
    from coordinator_core.ops.dispatch_emit import run_token

    held = run_token.escrowed(base, run_id)
    if held:
        return held
    prior = run_token._read_rec(base, run_id) or {}
    try:
        token = run_token.mint(
            base, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs",
            session_id=prior.get("session_id"), sizing_rel=sizing_rel, carry_prior=True,
        )
    except (OSError, ValueError):
        return None
    return token if run_token.escrow(base, run_id, token) else None


@register_op(PAUSED_RUNS_OP)
def _paused_runs_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.paused_runs" handler: `paused_runs` over the repo root; read-only, no params."""
    if repo_root is None:
        return _err(f"{PAUSED_RUNS_OP}: repo_root is required")
    return paused_runs(_root_of(repo_root))


@register_op(RESUME_PAUSED_OP)
def _resume_paused_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.resume_paused" handler: `resume_paused` over the repo root; composes, never launches."""
    if repo_root is None:
        return _err(f"{RESUME_PAUSED_OP}: repo_root is required")
    return resume_paused(params, _root_of(repo_root))
