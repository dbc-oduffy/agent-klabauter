"""Event-driven status refresh; no monitor, thread resume, or service repair."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import time
import uuid

from coordinator_core.agent_pipe import codex_app_server
from coordinator_core.agent_pipe.codex import CodexAdapter
from coordinator_core.session import host_session_registry
from .__main__ import cached_snapshot, snapshot
from .collect import load, save, bind_subagent_stop
from .model import warn
from . import MID_TURN, WORKFLOW_PROGRESS, session_server
from .render import render, render_native_title
from coordinator_core.tui_status.fields import _columns, terminal_columns
from coordinator_core.group_em.atomic_record import LockTimeout, holder_lock, write_json_atomic
from coordinator_core._settings_home import settings_home

EVENTS = ("SessionStart", "Stop", "SubagentStop", "PostCompact", WORKFLOW_PROGRESS, MID_TURN)
SUBAGENT_TRANSCRIPT_REASON = "mid-turn transcript is a subagent's or unreadable"
TRANSITION_EVENT = "RunTransition"
_RUN_SLOT_KEYS = ("run_id", "stage", "terminal_outcome", "fire_id", "exit_code", "next_action", "freshness")
# TRAP: a cold proxy spawn plus upgrade/initialize measures ~0.6s on Windows; a 0.2s handshake
# never completes ("no upgrade reply") and the title silently never lands. This runs off the
# hook's wait (warm op thread or detached child), so the bound can cover a cold spawn; the
# worst case is HANDSHAKE_TIMEOUT_S + REQUEST_TIMEOUT_S, enforced by _connect and the request deadline.
HANDSHAKE_TIMEOUT_S = 5.0
REQUEST_TIMEOUT_S = 2.0


COMPASS = "\U0001F9ED"


NATIVE_TITLE_COLUMNS = 80  # trap: Codex crops its native title near this width; without the budget the workflow slot falls past the crop


def status_title(value: dict) -> str:
    prefix = f"{COMPASS} " if value.get("group_em_holder") is True else ""
    return prefix + render_native_title(value, NATIVE_TITLE_COLUMNS - _columns(prefix))


def strip_compass(name: object) -> object:
    """The observed name without a leading compass; a name that was only the compass is None."""
    if isinstance(name, str) and name.startswith(COMPASS):
        return name[len(COMPASS):].strip() or None
    return name


def is_box_holder(sid: str) -> bool:
    """True only when the verified, live box holder is exactly this session; any read failure is False.

    invariant: reads standing, never grants it.
    """
    try:
        from coordinator_core.group_em import nomination
        holder = nomination.box_holder()
        return (isinstance(holder, dict) and holder.get("live") is True
                and str(uuid.UUID(str(holder.get("session_id")))) == sid)
    except Exception:  # noqa: BLE001 -- an unreadable record degrades to no marker
        return False


def apply_title(value: dict, cwd: str, *, existing_server_only: bool = False) -> dict:
    """One bounded metadata transaction, only in the confirmed loaded namespace."""
    sid = value["session_id"]
    title = status_title(value)
    preserve = getattr(host_session_registry, "preserve_task_title", None)
    if preserve is None:
        return {"updated": False, "reason": "owned original-task preservation API is unavailable"}
    record = session_server.read_record(sid) or session_server.read_record(value.get("thread_id"))
    port = None if record else session_server.read_directory_port(cwd)
    with ExitStack() as stack:
        connection = None
        if port is not None:
            try:
                connection = stack.enter_context(codex_app_server.connect_loopback(port, timeout=0.2))
            except codex_app_server.AppServerError:
                pass
        if connection is None and record and (existing_server_only or record.get("relocated")):
            connection = stack.enter_context(codex_app_server.connect_unix(record["sock"], timeout=0.2))
        if connection is None:
            if existing_server_only:
                return {"updated": False, "reason": "no existing Codex status endpoint"}
            argv = CodexAdapter().proxy_argv()
            if record:
                argv = [*argv, "--sock", record["sock"]]
            connection = stack.enter_context(codex_app_server._connect(argv, timeout=HANDSHAKE_TIMEOUT_S))
        deadline = time.monotonic() + REQUEST_TIMEOUT_S
        params = {"limit": 256}
        rollout_thread = value.get("thread_id")
        thread = None
        seen_cursors = set()
        while True:
            page = connection.request("thread/loaded/list", params, deadline) or {}
            loaded = page.get("data", [])
            if sid in loaded:
                thread = sid
                break
            if isinstance(rollout_thread, str) and rollout_thread in loaded:
                thread = rollout_thread
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                return {"updated": False, "reason": "invalid loaded-thread pagination cursor"}
            seen_cursors.add(cursor)
            params = {"limit": 256, "cursor": cursor}
        if thread is None:
            return {"updated": False, "reason": "thread is not in this loaded app-server namespace", "definitive": True}
        response = connection.request("thread/read", {"threadId": thread, "includeTurns": False}, deadline) or {}
        actual = response.get("thread") or {}
        if actual.get("id") != thread or not isinstance(actual.get("cwd"), str) or os.path.normcase(os.path.realpath(actual["cwd"])) != os.path.normcase(os.path.realpath(cwd)):
            return {"updated": False, "reason": "thread identity/repository did not match the status event", "definitive": True}
        # The identity owner performs the atomic metadata update. A status title
        # never becomes the source of truth for the task that was assigned. The registry is keyed
        # by the hook session id, never the thread id.
        actual_name = actual.get("name")
        if existing_server_only and isinstance(actual_name, str) and actual_name.startswith(COMPASS):
            title = status_title({**value, "group_em_holder": is_box_holder(sid)})
        record = preserve(sid, strip_compass(actual_name))
        if not isinstance(record, dict) or record.get("session_id") != sid or "original_task_title" not in record:
            return {"updated": False, "reason": "original task title was not durably preserved"}
        if actual.get("name") == title:
            return {"updated": False, "reason": "unchanged", "title": title, "definitive": True}
        connection.request("thread/name/set", {"threadId": thread, "name": title}, deadline)
    return {"updated": True, "title": title}


def current_workflow(sid: str) -> dict | None:
    """This exact session's current-registration run with `next_action`/`freshness` from its own fire's run view, or None; a failed read never reaches the title."""
    try:
        from coordinator_core.tui_status.session_status import SessionStatusStore, _with_run_view
        status = SessionStatusStore().read(sid)
        if status is None or status.run is None:
            return None
        run = status.run
        if run.fire_id and (run.next_action is None or run.freshness is None) and status.owner.repo_root is not None:
            run = _with_run_view(status.owner.repo_root, run)
        return asdict(run)
    except Exception:  # noqa: BLE001 -- the workflow slot degrades to absent
        return None


def rollout_thread_id(transcript_path: object) -> str | None:
    """Thread id a rollout carries: its session_meta `id`, else the filename's trailing UUID.

    TRAP: under codex-cli 0.172 the hook payload session_id is not the app-server thread id.
    """
    if not isinstance(transcript_path, str) or not Path(transcript_path).is_absolute():
        return None
    try:
        with open(transcript_path, encoding="utf-8") as handle:
            meta = json.loads(handle.readline())
        if meta.get("type") == "session_meta":
            return str(uuid.UUID(meta["payload"]["id"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        return str(uuid.UUID(Path(transcript_path).stem[-36:]))
    except ValueError:
        return None


def names_parent(transcript_path: str) -> bool | None:
    """Whether a rollout's first record names a parent (a subagent's transcript); None when unreadable."""
    try:
        with open(transcript_path, encoding="utf-8") as handle:
            meta = (json.loads(handle.readline()).get("payload") or {})
        source = meta.get("source")
        return bool(meta.get("parent_thread_id") or (isinstance(source, dict) and source.get("subagent")))
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def own_thread_id(payload: dict, sid: str) -> str | None:
    """The thread id the event's own `transcript_path` carries when it differs from `sid`, else None.

    A transcript that names a parent is a subagent's and never the session's own; `agent_transcript_path` is never read.
    """
    path = payload.get("transcript_path")
    thread_id = rollout_thread_id(path)
    if not thread_id or thread_id == sid or names_parent(path):
        return None
    return thread_id


def record_result(sid: object, event: str, result: dict) -> None:
    """Persist the latest refresh and retain workflow progress across lifecycle refreshes."""
    try:
        key = str(uuid.UUID(sid)) if isinstance(sid, str) else None
        if key is None:
            return
        directory = settings_home() / "state" / "codex-status"
        directory.mkdir(parents=True, exist_ok=True)
        entry = {"event": event, "at": time.time(), "updated": bool(result.get("updated")),
                 "reason": result.get("reason"), "title": result.get("title")}
        (directory / f"{key}.last-refresh.json").write_text(json.dumps(entry), encoding="utf-8")
        if event == WORKFLOW_PROGRESS:
            write_json_atomic(directory / f"{key}.last-workflow-progress.json", entry)
    except Exception as exc:  # noqa: BLE001 -- diagnostics never fail the refresh
        print(f"codex status: refresh outcome not recorded: {type(exc).__name__}: {exc}", file=sys.stderr)


def handle(payload: dict, event: str) -> dict:
    """Run one status refresh and record its outcome; emits no hook stdout."""
    result = _handle(payload, event)
    if result.get("reason") == SUBAGENT_TRANSCRIPT_REASON:
        return result  # keeps the session's own last receipt
    record_result(payload.get("session_id") if isinstance(payload, dict) else None, event, result)
    return result


def _transition_thread(stage_event: object, environ=None) -> str | None:
    """The `CODEX_SESSION_ID` thread uuid when the stage event names a run, else None."""
    raw = (os.environ if environ is None else environ).get("CODEX_SESSION_ID")
    if not raw or not isinstance(stage_event, dict) or not stage_event.get("run_id"):
        return None
    return str(uuid.UUID(raw))


def refresh_for_transition(stage_event: dict, repo_cwd: str, environ=None) -> dict:
    """Refresh the `CODEX_SESSION_ID` thread's title from a fire_wait stage event; never raises, failures are recorded."""
    try:
        sid = _transition_thread(stage_event, environ)
        if sid is None:
            return {"updated": False, "reason": "no calling Codex thread or no run in the stage event"}
        run = {key: stage_event.get(key) for key in _RUN_SLOT_KEYS}
        return handle({"session_id": sid, "cwd": repo_cwd, "run": run}, TRANSITION_EVENT)
    except Exception as exc:  # noqa: BLE001 -- a title failure never fails the wait
        return {"updated": False, "reason": f"{type(exc).__name__}: {exc}"}


_RETRY_BACKOFF_SECONDS = 30.0


def refresh_on_change(stage_event: dict, repo_cwd: str, environ=None) -> dict:
    """`refresh_for_transition` once per change of the run's (stage, terminal_outcome, freshness) for the `CODEX_SESSION_ID` thread; never raises."""
    try:
        sid = _transition_thread(stage_event, environ)
        if sid is None:
            return {"updated": False, "reason": "no calling Codex thread or no run in the stage event"}
        key = [stage_event.get(name) for name in ("stage", "terminal_outcome", "freshness")]
        seen = settings_home() / "state" / "codex-status" / f"{sid}.last-transition.json"
        try:
            last = json.loads(seen.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        if not isinstance(last, dict):
            last = {}
        run_id = str(stage_event["run_id"])
        runs = last.get("runs") if isinstance(last.get("runs"), dict) else {}
        if runs.get(run_id) == key:
            return {"updated": False, "reason": "run state unchanged since the last title refresh"}
        retry = last.get("retry")
        if isinstance(retry, dict) and retry.get("key") == [run_id, *key] and retry.get("after", 0) > time.time():
            return {"updated": False, "reason": "title refresh failed recently; backing off"}
        result = refresh_for_transition(stage_event, repo_cwd, environ)
        seen.parent.mkdir(parents=True, exist_ok=True)
        try:
            with holder_lock(seen, timeout=1.0, poll_interval=0.005):
                try:
                    current = json.loads(seen.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    current = {}
                current = current if isinstance(current, dict) else {}
                entry = {"runs": dict(current["runs"]) if isinstance(current.get("runs"), dict) else {}}
                if result.get("updated") or result.get("definitive") is True:
                    entry["runs"][run_id] = key
                else:
                    entry["retry"] = {"key": [run_id, *key], "after": time.time() + _RETRY_BACKOFF_SECONDS}
                scratch = seen.with_name(f"{seen.name}.{os.getpid()}.tmp")
                scratch.write_text(json.dumps(entry), encoding="utf-8")
                os.replace(scratch, seen)
        except LockTimeout:
            pass  # the title already changed; the next poll re-records the key
        return result
    except Exception as exc:  # noqa: BLE001 -- a title failure never fails the caller
        return {"updated": False, "reason": f"{type(exc).__name__}: {exc}"}


def _handle(payload: dict, event: str) -> dict:
    if event not in EVENTS and event != TRANSITION_EVENT:
        return {"updated": False, "reason": "not a status refresh event"}
    try:
        sid, cwd = payload.get("session_id"), payload.get("cwd")
        if not isinstance(sid, str) or not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return {"updated": False, "reason": "event lacks a genuine session identity/repository"}
        sid = str(uuid.UUID(sid))
        mid_turn = event == MID_TURN
        transcript = payload.get("transcript_path")
        # Refused before anything is read or written: apply_title would fall back to the child's thread.
        if mid_turn and isinstance(transcript, str) and names_parent(transcript) is not False:
            return {"updated": False, "reason": SUBAGENT_TRANSCRIPT_REASON}
        paths = []
        for key in ("transcript_path", "agent_transcript_path"):
            raw = payload.get(key)
            if isinstance(raw, str) and Path(raw).is_absolute():
                paths.append(raw)
        ownership = None
        child_path = payload.get("agent_transcript_path")
        if event == "SubagentStop" and isinstance(child_path, str) and Path(child_path).is_absolute():
            cache = settings_home() / "state" / "codex-status" / f"{sid}.json"
            with holder_lock(cache, timeout=0.05, poll_interval=0.005):
                state = load(cache, sid)
                try:
                    ownership = bind_subagent_stop(state, sid, Path(child_path))
                except (OSError, ValueError, TypeError, AttributeError):
                    warn(state, "SubagentStop child ownership could not be confirmed from its transcript")
                save(cache, state)
        progress = event == WORKFLOW_PROGRESS
        own = own_thread_id(payload, sid)
        value = cached_snapshot(sid) if progress else snapshot(
            {"session_id": sid, "rollouts": paths, **({"own_thread_id": own} if own else {})})
        if ownership is not None:
            value["subagent_stop_ownership"] = ownership
        if event == TRANSITION_EVENT:
            run = payload.get("run")
            if not isinstance(run, dict) or not run.get("run_id"):
                return {"updated": False, "reason": "transition event names no run"}
            value["workflow"] = {key: run.get(key) for key in _RUN_SLOT_KEYS}
        else:
            value["workflow"] = current_workflow(sid)
        value["text"] = render(value, columns=terminal_columns(), styled=True)
        if not progress:
            value["group_em_holder"] = is_box_holder(sid)
        thread_id = rollout_thread_id(payload.get("transcript_path"))
        if thread_id and thread_id != sid:
            value["thread_id"] = thread_id
        # A missing alias renders the `unregistered` label; a cwd or a guessed
        # UUID suffix is never substituted as a SendMessage identity.
        # Cached application history cannot establish the currently displayed title.
        # apply_title reads current native metadata before deciding unchanged.
        try:
            if progress or mid_turn:
                result = apply_title(value, cwd, existing_server_only=True)
            else:
                result = apply_title(value, cwd)
        except Exception as exc:
            return {"updated": False, "reason": f"{type(exc).__name__}: {exc}", "snapshot": value}
        if result.get("updated") and not progress:
            cache = Path(value["cache_path"])
            with holder_lock(cache, timeout=0.05, poll_interval=0.005):
                state = load(cache, sid)
                state["last_applied_title"] = result["title"]
                save(cache, state)
        return {**result, "snapshot": value}
    except Exception as exc:
        return {"updated": False, "reason": f"{type(exc).__name__}: {exc}"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", choices=EVENTS, required=True)
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        handle(payload, args.event)
    except Exception as exc:
        print(f"codex status: {type(exc).__name__}: {exc}", file=sys.stderr)
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
