"""coordinator_core.ops.research_rerun_emit_op -- op "research.rerun_emit": the dispatch.emit call that re-runs a halted or held research run.

Purpose: `research.close` replays the `rerun_emit` baked into a run's script at emit time, so a run emitted
under an older engine keeps that engine's form. This op recomputes the call under the running engine from the
run's own recorded emit input (the `dispatch.emit` command and reply in the fire journal that emitted this exact
run id) through `_cadence_rerun_emit`, the rule the emit itself applies.

Negative-spec: computes only (no write, no emit, no fire); never reads the baked `rerun_emit`; never falls back
to a parent run's current fire intake or sizing; refuses with a one-line reason when the input is not found.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op

OP_KEY = "research.rerun_emit"

#: Newest-first cap on the fire journals searched for the run's emit input.
JOURNAL_SCAN_CAP = 2000

_SCHEMA = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "description": "The halted or held research pipeline run."},
        "repo_root": {"type": "string", "description": "Repo holding the run; default the caller's worktree."},
    },
    "required": ["run_id"],
    "additionalProperties": False,
}

_CLOSE_SIZING = re.compile(r'(?<![\w$])"?sizing"?\s*:\s*("(?:[^"\\]|\\.)*")')
_EMIT_CALL = "dispatch.emit '"


def _refuse(message: str) -> CallerFacingValidationError:
    return CallerFacingValidationError(f"research.rerun_emit: {message}")


def _fire_registry(root: Path) -> Path:
    """The fire registry directory of ``root``'s repo; tests replace this."""
    from coordinator_core.ops.workflow_fire.fire import _registry_dir

    return _registry_dir(str(root))


def _emit_input_in(journal: bytes, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params of the journal's agent whose reply names ``run_id``, else None."""
    prompts: dict = {}
    found: Optional[dict] = None
    for raw in journal.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "agent" and isinstance(event.get("prompt"), str):
            prompts[event.get("id")] = event["prompt"]
        elif kind == "agent-response" and isinstance(event.get("result"), dict):
            if event["result"].get("run_id") != run_id or event.get("id") not in prompts:
                continue
            prompt = prompts[event["id"]]
            start = prompt.find(_EMIT_CALL)
            if start < 0:
                continue
            try:
                value, _ = json.JSONDecoder().raw_decode(prompt, start + len(_EMIT_CALL))
            except ValueError:
                continue
            if isinstance(value, dict):
                found = value
    return found


def recorded_emit_input(root: Path, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params that emitted ``run_id``, read from the newest fire journal whose emit reply names that exact run id.

    Never raises; None when no journal records it.
    """
    try:
        headless = _fire_registry(root) / "headless"
        journals = sorted(
            ((p.stat().st_mtime, p) for p in headless.glob("*/journal.jsonl")), key=lambda item: item[0], reverse=True
        )
    except (OSError, RuntimeError):
        return None
    needle = run_id.encode("utf-8")
    for _mtime, path in journals[:JOURNAL_SCAN_CAP]:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if needle not in data:
            continue
        found = _emit_input_in(data, run_id)
        if found is not None:
            return found
    return None


def _normalized(root: Path, sizing_rel: str) -> str:
    from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel

    return str(normalize_sizing_rel(root, sizing_rel))


def _segments(root: Path, script: Path, run_id: str, emit_input: dict) -> list:
    """`(manifest, inputs, None)` stand-ins carrying exactly what `_cadence_rerun_emit` reads, from the run's receipt and emit input."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    receipt = _read_receipt(script)
    rows = receipt.get("segments") if receipt else None
    if not isinstance(rows, list) or not rows:
        raise _refuse(f"{run_id} has no emission receipt segments to recompute from")
    subjects = tuple(emit_input.get("subjects") or ())
    scratch = f"{RUN_DIR_ROOT}/{run_id}"
    return [
        (
            SimpleNamespace(pipeline=str(row.get("pipeline") or "")),
            SimpleNamespace(
                brief=str(receipt.get("brief") or ""), scratch_dir=scratch, subjects=subjects,
                flags=dict(row.get("flags") or {}), lists={k: list(v) for k, v in (row.get("lists") or {}).items()},
                segment_key=row.get("segment") if len(rows) > 1 else None,
            ),
            None,
        )
        for row in rows
        if isinstance(row, dict)
    ]


@register_op(OP_KEY, params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "research.rerun_emit": param `run_id` (a halted or held research run), `repo_root` (optional).

    Returns `{"ok": True, "op": "dispatch.emit", "params": {...}}`, the call that re-runs the run, recomputed under
    the running engine. Refuses (caller-facing, one line) a run that is neither halted nor held, a run whose
    emit input no fire journal records, a sizing that the input and the run's `research.close` disagree on, and
    a shape with no re-run form. Writes nothing.
    """
    from coordinator_core.ops.dispatch_emit import pipeline_run, run_hold
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.op import _cadence_rerun_emit

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id.startswith("pipeline-research-"):
        raise _refuse("run_id must name a pipeline-research-* run")
    given_root = params.get("repo_root") or repo_root
    if not given_root:
        raise _refuse("no repo root")
    root = Path(given_root)
    state = pipeline_run.pipeline_run_state(root, run_id)
    if state == "unknown":
        raise _refuse(f"{run_id} is not an emitted pipeline run under {root.as_posix()}")
    held = run_hold.read_hold_state(root / RECORD_DIR_ROOT / run_id).kind != run_hold.ABSENT
    if state != "halted" and not held:
        raise _refuse(f"{run_id} is neither halted nor held (state {state})")
    script = pipeline_run.emitted_pipeline_run(root, run_id)
    emit_input = recorded_emit_input(root, run_id)
    if emit_input is None:
        raise _refuse(f"no fire journal records the dispatch.emit input that emitted {run_id}")
    try:
        close_sizing = [json.loads(m) for m in _CLOSE_SIZING.findall(script.read_text(encoding="utf-8"))]
    except (OSError, ValueError):
        close_sizing = []
    close_sizing = next((s for s in close_sizing if isinstance(s, str) and s), None)
    given = emit_input.get("from_sizing")
    if isinstance(given, str) and given and close_sizing and _normalized(root, given) != _normalized(root, close_sizing):
        raise _refuse(f"the emit input's sizing {given} and the run's research.close sizing {close_sizing} disagree")
    sizing = given if isinstance(given, str) and given else close_sizing
    replay = {**emit_input, **({"from_sizing": sizing} if sizing else {})}
    rerun = _cadence_rerun_emit(
        root, _segments(root, script, run_id, emit_input), {**replay, "local_only": bool(emit_input.get("local_only"))}
    )
    if not rerun:
        raise _refuse(f"{run_id} has no re-run form (local-only or subject-bearing emit)")
    return {"ok": True, "op": "dispatch.emit", "params": rerun}
