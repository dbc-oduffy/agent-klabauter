"""
coordinator_core.hooks.nudge_em_code_dispatch — the PreToolUse(Write|Edit) verdict `op()`.

The main EM writes product code by hand while the work is small. `op()` answers only:
  - a size-stage spawn of a live run that has bound no sizing, writing a product file (deny);
  - an EM write to a path a live Workflow run owns (`_em_post_fire`; terminal recovery admits);
  - a run of code edits without an engine submission: a reminder, then a timed pause
    (`edit_count_verdict`; the pause is a deny, PM ruling 2026-12-24).

Consumed in-process by `write_guards.nudge_em_code_dispatch`; registers no op.

Tripwire: coordinator-tripwires.md § NUDGE-EM-CODE-DISPATCH
"""

from __future__ import annotations

import os
import time

from coordinator_core import request_cwd
from coordinator_core._hook_envelope import context_only, deny
from coordinator_core.hooks._em_write_budget import (
    _enclosing_repo_root,
    _is_bootstrap_or_out_of_repo,
    _is_scratch_or_tmp,
)
from coordinator_core.hooks.dispatch_escape import _resolve_session_id_op
from coordinator_core.hooks.doc_data_extensions import _DOC_DATA_EXTENSIONS
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session.dispatch_nudge_sentinel import (  # noqa: F401 -- re-bound for tests
    sentinel_path as dispatch_nudge_sentinel_path,
)

GENERATES: list = []


def _describe_edit(payload: dict) -> str:
    tool_name = payload.get("tool_name") or "Write/Edit"
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    edits = tool_input.get("edits")
    if isinstance(edits, list) and edits:
        return f"{tool_name}: {len(edits)} string replacement(s) in this call"
    if "old_string" in tool_input:
        return f"{tool_name}: string replacement"
    if "content" in tool_input:
        return f"{tool_name}: full-file content write"
    return f"{tool_name} on this file"


def _build_dispatch_brief(file_path: str, executor_type: str, edit_description: str) -> str:
    del file_path
    return "\n".join(
        [
            f"type: {executor_type}",
            f"task: {edit_description}",
        ]
    )


def _is_scratch_py(file_path: str) -> bool:
    """A `.py` file under a `scratch/` directory: the probe-script shape."""
    if os.path.splitext(file_path)[1].lower() != ".py":
        return False
    abs_path = os.path.abspath(file_path)
    root = _enclosing_repo_root(abs_path)
    below = os.path.relpath(abs_path, root) if root else abs_path
    return "scratch" in below.replace("\\", "/").split("/")[:-1]


_SIZE_STAGE_DENY = (
    "Size stage: change no file but the sizing. The run's execute stage makes the change "
    "and its review checks it."
)


def _size_stage_write_deny(payload: dict) -> dict | None:
    """A product write by a spawn of a live raw-ask run that has bound no sizing: only the size
    stage runs then, and a fix it writes ships unreviewed. The writer is attributed by its spawn
    transcript's workflow dir; any other subagent, or one that cannot be attributed, passes."""
    tool_input = payload.get("tool_input") or {}
    file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(file_path, str) or not file_path:
        return None
    if os.path.splitext(file_path)[1].lower() in _DOC_DATA_EXTENSIONS:
        return None
    if _is_bootstrap_or_out_of_repo(file_path):
        return None
    from coordinator_core import warp_live
    from coordinator_core.hooks.nudge_unrouted_sizing import _repo_root
    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel

    try:
        spawn = terminal_commit_params_channel.spawn_transcript_path(payload)
    except Exception:
        return None
    if spawn is None:
        return None
    root = _repo_root(payload)
    session_id = payload.get("session_id")
    if root is None or not isinstance(session_id, str):
        return None
    try:
        run = warp_live.size_stage_run(root, session_id, os.path.dirname(spawn))
    except Exception:
        return None
    if run is None:
        return None
    return apply_guard_level("nudge-em-code-dispatch", deny("PreToolUse", _SIZE_STAGE_DENY))


def _post_fire_deny(session_id: str, paths: tuple[str, ...] = (), root: str | None = None) -> dict | None:
    """The advisory record for the main EM's edit of a path a live Workflow run owns; None with no
    live run. With `paths`, one must be a path a live run declares under `root`. Any read failure is
    no signal."""
    from coordinator_core.hooks import _em_post_fire

    if not root or not _em_post_fire.fired(session_id, root):
        return None
    if paths and not any(_em_post_fire.is_product_path(p, root, session_id) for p in paths):
        return None
    return _em_post_fire.deny_envelope(session_id, None, paths)


def _edit_paths(tool_input: dict, cwd: object) -> tuple[str, ...]:
    """Every path the call writes: file_path, a NotebookEdit's notebook_path and each edits[]
    path, made absolute against `cwd`."""
    raw = [
        tool_input.get("file_path") or tool_input.get("Path") or tool_input.get("TargetFile"),
        tool_input.get("notebook_path"),
    ]
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        raw.extend((e.get("file_path") or e.get("Path")) for e in edits if isinstance(e, dict))
    base = cwd if isinstance(cwd, str) and cwd else request_cwd.current()
    return tuple(
        p if os.path.isabs(p) else os.path.join(base, p)
        for p in raw
        if isinstance(p, str) and p
    )


def _engine_use(session_id: str, root: str) -> str | None:
    """The id of the session's bound engine fire or run; None when it has none."""
    from pathlib import Path

    from coordinator_core.tui_status.session_status import SessionStatusStore

    binding = SessionStatusStore().bound_run(session_id, Path(root))
    return None if binding is None else binding[2] or binding[1]


#: `deny_registry` name of the timed pause; the size-stage deny keeps its own, advisory, name.
PAUSE_GUARD = "em-code-edit-pause"


def is_counted_code_path(path: str) -> bool:
    """True for a file whose edit counts: in a repo, not docs or data, not scratch."""
    return (
        os.path.splitext(path)[1].lower() not in _DOC_DATA_EXTENSIONS
        and not _is_bootstrap_or_out_of_repo(path)
        and not _is_scratch_or_tmp(path)
    )


def edit_count_verdict(payload: dict, session_id: str, path: str, root: str | None) -> dict | None:
    """Count a main-EM code edit (`xs_lane_budget.count_code_edit`): a context-only reminder at REMIND_AT,
    a deny while a pause runs, else None. Docs, data, scratch files, a session with a live run, one under
    an engine-free skill and one the PM told to work by hand are never paused. Any error answers None."""
    if not root or not session_id:
        return None
    if not is_counted_code_path(path):
        return None
    try:
        from coordinator_core.hooks import _em_post_fire
        from coordinator_core.session import xs_lane_budget
        from coordinator_core.session.skill_engine_role import engine_free_in_force

        if _em_post_fire.fired(session_id, root):
            return None
        if engine_free_in_force(root, session_id, payload.get("transcript_path")):
            return None

        def by_hand() -> bool:
            return _em_post_fire.pm_directed_hand_work(session_id, root)

        count, left = xs_lane_budget.count_code_edit(
            root, session_id, _engine_use(session_id, root), time.time(), by_hand
        )
        if left > 0:
            text = (
                f"Code edits paused: {count} in a row without an engine submission. The pause ends in "
                f"{max(1, round(left / 60))} min, or when you submit what is left: `engine-ask`."
            )
            return apply_guard_level(PAUSE_GUARD, deny("PreToolUse", text))
        if count != xs_lane_budget.REMIND_AT or by_hand():
            return None
    except Exception:
        return None
    return context_only(
        "PreToolUse",
        f"Code edits: {count} in a row without an engine submission; at {xs_lane_budget.PAUSE_AT} they pause for "
        f"{xs_lane_budget.PAUSE_S / 60:.0f} min. Submit what is left: `engine-ask`.",
    )


def op(payload: dict) -> dict | None:
    """The verdict for one write (`_judge_edit`), under one `warp_live.listing_scope` so session-wide
    lookups run once per check."""
    from coordinator_core.warp_live import listing_scope

    with listing_scope():
        return _judge_edit(payload)


def _judge_edit(payload: dict) -> dict | None:
    """The verdict for one raw PreToolUse write payload, or None to stay silent.

    A subagent or inside-engine worker payload (`is_non_em_worker_payload`) is judged only as a
    size-stage run spawn (`_size_stage_write_deny`). For the main EM, a path a live Workflow run
    owns draws `_post_fire_deny` unless terminal engine-failure recovery is authorized; a halted or
    landed run owns nothing. Scratch Python edits do not advance the count. Every other write is
    admitted at every guard level; a code edit is counted (`edit_count_verdict`).
    """
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    if is_non_em_worker_payload(payload):
        return _size_stage_write_deny(payload)

    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    paths = _edit_paths(tool_input, payload.get("cwd"))
    if not paths:
        return None

    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks.nudge_unrouted_sizing import _repo_root

    session_id = _resolve_session_id_op(payload)
    root = _repo_root(payload)
    recovering = _em_post_fire.terminal_recovery_authorized(root or "", session_id)
    if not recovering:
        post_fire = _post_fire_deny(session_id, paths, root)
        if post_fire is not None:
            return post_fire

    file_path = tool_input.get("file_path") or tool_input.get("Path") or tool_input.get("TargetFile")
    if not file_path or _is_bootstrap_or_out_of_repo(file_path):
        return None

    if _is_scratch_py(file_path):
        return None

    return None if recovering else edit_count_verdict(payload, session_id, paths[0], root)
