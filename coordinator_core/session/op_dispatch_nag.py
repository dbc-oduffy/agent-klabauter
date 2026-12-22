"""Cheap DIY-nag detector for a non-Claude EM's coordinator-invoke op dispatch.

Zero spawns: the edit is measured in-process by `xs_lane_budget.applied_changes`, throttled per
session. Advisory only: every failure returns None.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.session import xs_lane_budget

THROTTLE_SECONDS = 30
CHECK_SECONDS = 5
_STAMP_FILENAME = "op-dispatch-nag.stamp"
_CHECK_STAMP_FILENAME = "op-dispatch-nag.checked"
_SUBAGENT_ROLES = ("worker", "reviewer", "workflow-agent")
_FAMILIES = ("codex", "grok", "agy", "mistral", "muse")
_ENGINE_RECORD_PREFIXES = (".coordinator-local/", "state/")


def caller_family(env: Mapping[str, str]) -> Optional[str]:
    """codex|grok|agy|mistral|muse for a non-Claude EM caller, None for Claude, a subagent or an unmarked caller."""
    if env.get("COORDINATOR_AGENT_ROLE") in _SUBAGENT_ROLES:
        return None
    for key in ("COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR"):
        val = (env.get(key) or "").strip().lower()
        if val:
            return val if val in _FAMILIES else None
    if env.get("CODEX_THREAD_ID"):
        return "codex"
    if env.get("ANTIGRAVITY_CONVERSATION_ID") or env.get("AGY_SESSION_ID"):
        return "agy"
    return None


def _own_paths(repo_root, session_id: str, rec: Optional[dict] = None) -> list[str]:
    """Repo-relative paths the session's lane record holds: the hand edits attributed to this session.

    Absent or corrupt record, or a path outside the repo, contributes nothing: other sessions'
    dirt in the shared worktree is never this session's edit.
    """
    if rec is None:
        rec = xs_lane_budget.read_lane(repo_root, session_id)
    if not rec or rec.get("corrupt"):
        return []
    out: list[str] = []
    for raw in rec["paths"]:
        if not isinstance(raw, str) or not raw:
            continue
        rel = raw.replace("\\", "/")
        if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":") or rel.split("/", 1)[0] == "..":
            continue
        if rel not in out:
            out.append(rel)
    return out


def _measure(repo_root: str, base_sha: str, paths: list[str], unexamined: Optional[list] = None) -> tuple[int, int]:
    """(files, lines) of the uncommitted edit within `paths` against `base_sha`, read in-process.

    A file absent at the base (untracked) counts all its lines; a binary file counts as a file.
    `.coordinator-local` and `state/` are engine-written records, never a hand edit, so they are
    not counted. No spawn, none for empty `paths`. A list passed as `unexamined` stops the count once over
    the XS bound, making the figures lower bounds, and receives the paths left unread.
    """
    if not paths:
        return 0, 0
    kept = [p for p in paths if not p.startswith(_ENGINE_RECORD_PREFIXES)]
    changes = xs_lane_budget.applied_changes(
        repo_root, {"base_sha": base_sha, "paths": kept}, unexamined) if kept else []
    return len(changes), sum(n for _rel, n in changes)


def _within(stamp: Path, now: float, window: float) -> bool:
    try:
        text = stamp.read_text(encoding="ascii").strip()
        if not text:
            return now - stamp.stat().st_mtime < window
        return now - float(text) < window
    except (OSError, ValueError):
        return False


def _mark(stamp: Path, now: float) -> None:
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(repr(now), encoding="ascii")


def _claim(stamp: Path, now: float, window: float) -> bool:
    """True for exactly one of any concurrent callers when no fresh stamp stands: the winner creates it exclusively.

    A stale stamp is renamed away first, and only the caller whose rename took a stale file goes on to
    create; a rename that took a fresh stamp (a peer claimed in between) loses.
    """
    stamp.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(stamp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _within(stamp, now, window):
                return False
            grave = stamp.with_name(f"{stamp.name}.{uuid.uuid4().hex}")
            try:
                os.replace(stamp, grave)
            except OSError:
                return False
            fresh = _within(grave, now, window)
            if fresh:
                try:
                    os.link(grave, stamp)
                except OSError:
                    pass
            grave.unlink(missing_ok=True)
            if fresh:
                return False
            continue
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(repr(now))
        return True
    return False


def mark_nag_emitted(repo_root, session_id: Optional[str]) -> None:
    """Open the nag window for this session; the writer calls it once the nag is on the wire. Never raises."""
    try:
        if repo_root is None or not session_id:
            return
        _mark(xs_lane_budget.lane_path(repo_root, session_id).parent / _STAMP_FILENAME, time.time())
    except Exception:
        return


def advisory_for_assignment(repo_root, session_id: Optional[str], env: Mapping[str, str]) -> Optional[str]:
    """The engine-first nag for an agent-assignment event (e.g. muse `subagent_spawn`), else None.

    Assignment is the event, not an XS edit bound: no lane measurement. Throttle is the same
    stamp window as the dispatch nag; the stamp is written only on emit (`mark_nag_emitted`).
    A worker caller (`caller_family` is None for worker roles) is never nagged.
    """
    try:
        if repo_root is None or not session_id:
            return None
        family = caller_family(env)
        if family is None:
            return None
        stamp = xs_lane_budget.lane_path(repo_root, session_id).parent / _STAMP_FILENAME
        if _within(stamp, time.time(), THROTTLE_SECONDS):
            return None
        from coordinator_core import warp_fire

        # repeat=True: assignment is a recurring event, so the terse nag must survive the
        # one-shot first fire (a first call consumed unseen would otherwise silence every spawn).
        if family == "codex":
            return warp_fire.nag_text(session_id, host=family, codex_env=env, repeat=True) or None
        return warp_fire.nag_text(session_id, host=family, repeat=True) or None
    except Exception:
        return None


def advisory_for_dispatch(repo_root, session_id: Optional[str], env: Mapping[str, str]) -> Optional[str]:
    """The DIY nag text when a non-Claude EM's own uncommitted edit exceeds the XS bound, else None.

    "Own" is the paths in the session's lane record; a session with none is never nagged, however
    dirty the shared worktree is.

    Surface-agnostic: needs no prior op call, only repo root, session id and caller env. A hook on
    a surface the EM always crosses (the only cover for an EM that edits and never invokes an op)
    calls this directly; hook wiring is DoE-owned. It never stamps the nag window: the writer that
    put the nag on the wire calls `mark_nag_emitted`.
    """
    try:
        if repo_root is None or not session_id:
            return None
        family = caller_family(env)
        if family is None:
            return None
        hub = xs_lane_budget.lane_path(repo_root, session_id).parent
        stamp, checked = hub / _STAMP_FILENAME, hub / _CHECK_STAMP_FILENAME
        now = time.time()
        # Trap: the nag window is stamped only on emit. Stamping it per check let an under-bound check
        # swallow the nag for the edit that crossed the bound moments later (grok C3, 2026-11-14).
        if _within(stamp, now, THROTTLE_SECONDS) or not _claim(checked, now, CHECK_SECONDS):
            return None
        rec = xs_lane_budget.read_lane(repo_root, session_id)
        paths = _own_paths(repo_root, session_id, rec)
        unexamined: list = []
        files, lines = _measure(str(repo_root), rec["base_sha"], paths, unexamined) if paths else (0, 0)
        if files <= xs_lane_budget.BUDGET_FILES and lines <= xs_lane_budget.BUDGET_LINES:
            return None
        from coordinator_core import warp_fire

        size: dict = {"edit_size": (files, lines)}
        if unexamined:
            size["edit_size_truncated"] = True
        if family == "codex":
            size["codex_env"] = env
        return warp_fire.nag_text(session_id, host=family, **size) or None
    except Exception:
        return None
