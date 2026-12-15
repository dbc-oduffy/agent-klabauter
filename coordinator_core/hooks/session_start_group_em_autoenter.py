"""coordinator_core.hooks.session_start_group_em_autoenter -- SessionStart op: a session the PM starts in the group-em home enters Group EM standing.

Port of coordinator-content-repo `coordinator/hooks/scripts/session-start-group-em-autoenter.py`. `startup` in
the home enters; `resume`/`clear`/`compact` re-enter only when this session already holds the
standing; anything else is silent. Entry runs the in-process `groupem.enter` op with
`entry_evidence="home-start"`, which verifies the proof from the session's own transcript.
Never supersedes, never sends, never blocks; any failure degrades to silence.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.group_em import gem_home, human_entry
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.ipc import register_op
from coordinator_core.warm.entry_seam import reentrant_dispatch

_ROSTER_COMMAND = "coordinator-invoke groupem.enter"
_WATCH_COMMAND = "group-em-watch --until-event (run_in_background)"
_REENTRY_SOURCES = frozenset({"resume", "clear", "compact"})
_TYPE_IT_HINT = "Type `/group-em` to enter by hand."
_NOT_ENTERED_HEADS = {
    6: "stale engine payload refused",
    7: "engine refused",
    8: "human entry unproven",
}
_BOX_SPECS_RESPAWN_FLOOR_S = 600
_ENGINE_ROOT = Path(__file__).resolve().parents[2]


def should_enter(source: str, session_id: str, holder: Optional[dict]) -> bool:
    if source == "startup":
        return True
    if source in _REENTRY_SOURCES:
        return bool(holder) and holder.get("session_id") == session_id
    return False


def _detached_kwargs() -> dict:
    from coordinator_core.win_portability import no_console_creationflags

    kwargs = dict(no_console_creationflags())
    if sys.platform == "win32":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _spawn_detached(script: Path) -> None:
    subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **_detached_kwargs(),
    )


def _spawn_autolink() -> None:
    try:
        script = _ENGINE_ROOT / "coordinator" / "bin" / "unimatrix-autolink.py"
        if script.is_file():
            _spawn_detached(script)
    except Exception:  # noqa: BLE001
        pass


def _load_bin_module(bin_dir: Path, filename: str, name: str) -> Optional[ModuleType]:
    path = bin_dir / filename
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _box_specs_block(bin_dir: Path, payload: dict) -> Optional[str]:
    from datetime import datetime

    specs = _load_bin_module(bin_dir, "group-em-box-specs.py", "_gem_autoenter_box_specs")
    if specs is None:
        return None
    path = specs.cache_path()
    cache = specs.read_cache(path)
    try:
        raw_peers = json.loads(path.read_text(encoding="utf-8")).get("peers")
    except (OSError, ValueError, AttributeError):
        raw_peers = None
    peers = [p for p in raw_peers if isinstance(p, str)] if isinstance(raw_peers, list) else []
    now = datetime.now().astimezone()
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        age = None
    names = peers or list(cache["boxes"])
    if age is None:
        stale = True
    elif age < _BOX_SPECS_RESPAWN_FLOOR_S:
        stale = False
    else:
        stale = age > specs.DEFAULT_MAX_AGE_S or specs.cache_needs_refresh(cache, names, now)
    if stale:
        refresher = bin_dir / "group-em-box-specs-refresh.py"
        try:
            if refresher.is_file():
                _spawn_detached(refresher)
        except Exception:  # noqa: BLE001
            pass
    return "Box specs: group-em-box-specs (cache refreshes in the background)."


def _box_blocks(repo_root: str, session_id: str, entered: dict, bin_dir: Path) -> list:
    """The owed box-notice sends and the box specs; each block fails open."""
    blocks: list = []
    try:
        notice_mod = _load_bin_module(_ENGINE_ROOT / "coordinator" / "bin", "group-em-box-notice.py", "_gem_autoenter_box_notice")
        if notice_mod is not None:
            away = frozenset(
                p.get("session_id")
                for p in (entered.get("roster") or [])
                if str(p.get("state") or "").startswith("PAUSED:away")
            )
            notice = notice_mod.build_notice("entered", repo_root, session_id, skip_session_ids=away)
            blocks.append(notice_mod.render_sends_pointer(notice))
    except Exception:  # noqa: BLE001
        pass
    try:
        specs_block = _box_specs_block(bin_dir, entered)
        if specs_block:
            blocks.append(specs_block)
    except Exception:  # noqa: BLE001
        pass
    return blocks


def _enter(cwd: str, session_id: str) -> tuple:
    """`(exit_code, entered, stderr)` with the exit codes `group-em-enter` reports."""
    try:
        entered = reentrant_dispatch(
            "groupem.enter",
            {"repo_root": cwd, "caller_session_id": session_id, "entry_evidence": human_entry.HOME_START},
            repo_root=Path(cwd),
        )
    except Exception as exc:  # noqa: BLE001
        return 7, {}, f"group-em-enter: engine path failed and this CLI does not silently fall back — {exc}"
    if not isinstance(entered, dict):
        entered = {}
    standing = entered.get("standing") or {}
    if entered.get("refusal"):
        return int(entered.get("exit_code") or 8), {}, str(standing.get("message"))
    if not standing.get("claimed") and entered.get("digest") is not None:
        return 6, {}, "group-em-enter: engine returned a digest under an unclaimed standing -- refusing the result"
    return (0 if standing.get("claimed") else 5), entered, ""


def render_entry_context(
    payload: dict, exit_code: int, stderr: str, box_blocks: Optional[list] = None
) -> str:
    """Thin pointer: the standing verdict, counts, owed obligations and the command that lists the roster."""
    if exit_code in _NOT_ENTERED_HEADS or not payload:
        detail = (stderr or "").strip().splitlines()
        reason = detail[-1] if detail else ("groupem.enter returned no result" if not payload else "no detail reported")
        head = _NOT_ENTERED_HEADS.get(exit_code, f"exit code {exit_code}")
        return (
            f"Group EM entry NOT ENTERED ({head}): {reason[:120]}. "
            "Not Group EM until entry succeeds."
        )

    standing = (payload or {}).get("standing") or {}
    if not standing.get("claimed"):
        message = str(standing.get("message") or "nomination refused")[:120]
        return f"Group EM entry REFUSED: {message}. No roster built; not a standing-ownership problem."

    roster = payload.get("roster") or []
    digest = payload.get("digest") or {}
    candidates = sum(1 for peer in roster if peer.get("candidate"))
    considered = payload.get("roster_considered")
    seen = considered if isinstance(considered, int) and not isinstance(considered, bool) else "?"
    lines = [
        f"Group EM entry ACTIVE: roster {len(roster)}/{seen}, {candidates} candidate(s), "
        f"digest {len(digest.get('entries') or [])} offerable. Roster and digest: {_ROSTER_COMMAND}. "
        f"Arm the watch first: {_WATCH_COMMAND}."
    ]
    if standing.get("displaced_holder"):
        lines.append(
            f"DISPLACED holder {standing['displaced_holder']}"
            + (": still running, tell it this turn." if standing.get("displaced_holder_live") else ": not running.")
        )
    lines.extend(box_blocks or [])
    return "\n".join(lines)


def compute_context(payload: dict, plugin_root: Optional[str] = None) -> Optional[str]:
    source, session_id, cwd = (payload.get(k) for k in ("source", "session_id", "cwd"))
    if not (isinstance(source, str) and isinstance(session_id, str) and session_id):
        return None
    if not (isinstance(cwd, str) and cwd):
        return None
    if not gem_home.is_home(cwd):
        return None
    holder = gem_home.gem_holder() if source in _REENTRY_SOURCES else None
    if not should_enter(source, session_id, holder):
        return None

    _spawn_autolink()
    code, entered, stderr = _enter(cwd, session_id)
    boxes: list = []
    if code == 0 and (entered.get("standing") or {}).get("claimed"):
        bin_dir = Path(plugin_root) / "bin" if plugin_root else _ENGINE_ROOT / "coordinator" / "bin"
        boxes = _box_blocks(cwd, session_id, entered, bin_dir)
    context = render_entry_context(entered, code, stderr, boxes)
    if code in _NOT_ENTERED_HEADS or not entered:
        context = f"{context}\n\n{_TYPE_IT_HINT}"
    return context or None


@register_op("hooks.session_start_group_em_autoenter")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        from coordinator_core.warm.caller_context import resolve_caller_context

        plugin_root = resolve_caller_context(payload).plugin_root
    except Exception:  # noqa: BLE001
        plugin_root = None
    try:
        context = compute_context(payload, plugin_root)
    except Exception:  # noqa: BLE001
        context = None
    return context_only("SessionStart", context) if context else no_advisory()
