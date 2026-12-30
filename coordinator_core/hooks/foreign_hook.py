"""hooks.foreign_hook and hooks.foreign_hook_warm: another plugin's or repo's Python hook, answered
through a plugin hook host instead of one interpreter start per call.

The native door is the only caller of `hooks.foreign_hook`. It sends the ticket it made, the command
words, the event and its caller's whole environment, and starts the command itself unless this op
answers that a host has the call. The environment goes to the host and nowhere else: it is never put
in a log, a row, a file or an error text. The verdict is the script's own, so this module is no engine
guard: it binds no guard name or class and applies no guard level.

A request with `"guard": true` is for a script that may block and that the door starts itself on any
answer but `done` or `overdue`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core import hook_registrations as registrations
from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.hooks import plugin_script_legs
from coordinator_core.hooks.event_dispatch import matcher_subject
from coordinator_core.ipc import register_op
from coordinator_core.telemetry import op_row_fields
from coordinator_core.warm import foreign_hook_host

GENERATES: list = []

OP_NAME = "hooks.foreign_hook"
WARM_OP_NAME = "hooks.foreign_hook_warm"

_TICKET = re.compile(r"[0-9a-f]{16,64}\Z")
#: Ticket records older than this are swept; no hook runs longer.
_TICKET_KEEP_SECS = 3600.0
_SWEEP_EVERY_SECS = 600.0
_NOT_STARTED = "\nnot_started"
_QUEUED = "\nqueued"

_last_sweep = 0.0


def _reply(
    state: str,
    code: int = 0,
    stdout: bytes = b"",
    stderr: bytes = b"",
    *,
    guard: bool = False,
    queued: bool = False,
) -> dict:
    """Contract: the door's reply shape. `state` is `done`, `running`, `not_started`, `lost` or, for
    a guard, `overdue`. A guard reply also carries both streams' exact bytes in base64, and `queued`
    on a `not_started` whose call waited out its queue time."""
    reply = {
        "state": state,
        "exit_code": code,
        "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"),
    }
    if guard:
        reply["stdout_b64"] = base64.b64encode(stdout).decode("ascii")
        reply["stderr_b64"] = base64.b64encode(stderr).decode("ascii")
        if queued:
            reply["queued"] = True
    return reply


def _waited_out(answer) -> bool:
    return answer.state == "not_started" and answer.stderr == foreign_hook_host.NO_ANSWER_QUEUED


def _from_answer(answer, guard: bool = False) -> dict:
    if answer.state == "done":
        return _reply("done", answer.code or 0, answer.stdout, answer.stderr, guard=guard)
    return _reply(answer.state, guard=guard, queued=_waited_out(answer))


def _ticket_folder() -> Path:
    return foreign_hook_host._server_dir() / "tickets"


def _sweep(folder: Path) -> None:
    global _last_sweep
    now = time.time()
    if now - _last_sweep < _SWEEP_EVERY_SECS:
        return
    _last_sweep = now
    for path in folder.iterdir():
        try:
            if now - path.stat().st_mtime > _TICKET_KEEP_SECS:
                path.unlink()
        except OSError:
            pass


def _recorded(folder: Path, ticket: str, guard: bool) -> Optional[dict]:
    """The answer to a repeated ask, or None when no ask of this ticket was recorded."""
    try:
        record = (folder / ticket).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if record.endswith(_NOT_STARTED):
        queued = record[: -len(_NOT_STARTED)].endswith(_QUEUED)
        return _reply("not_started", guard=guard, queued=queued)
    if not record:
        return _reply("running", guard=guard)
    root, _, lane = record.partition("\n")
    if lane:
        return _from_answer(foreign_hook_host.result(root, ticket, lane=lane, guard=True), True)
    return _from_answer(foreign_hook_host.result(root, ticket))


def _claim(folder: Path, ticket: str, record: str) -> bool:
    """Record the ticket before any host sees it. False when another ask already holds it."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sweep(folder)
    try:
        fd = os.open(folder / ticket, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(record)
    return True


def _route(words: list) -> Optional[tuple]:
    """(interpreter or None, script, args) from the words after the op name."""
    if words and words[0] != "--":
        return None, words[0], ()
    if len(words) >= 3:
        return words[1], words[2], tuple(words[3:])
    return None


def foreign_hook(request: dict) -> dict:
    """Contract: `request` holds `ticket`, `words` (the command after the op name), `env` (the
    caller's whole environment), `cwd`, `stdin` (the event as received) and, for a script that may
    block, `guard`. Answers `_reply`'s shape; `not_started` means the script has not run and never
    will under this ticket."""
    ticket, words, env, stdin = (request.get(k) for k in ("ticket", "words", "env", "stdin"))
    guard = request.get("guard") is True
    if not (
        isinstance(ticket, str) and _TICKET.match(ticket)
        and isinstance(words, list) and all(isinstance(w, str) for w in words)
        and isinstance(env, dict) and isinstance(stdin, str)
    ):
        return _reply("not_started", guard=guard)
    route = _route(words)
    if route is None or not foreign_hook_host._in_warm_engine():
        return _reply("not_started", guard=guard)
    try:
        folder = _ticket_folder()
        seen = _recorded(folder, ticket, guard)
        if seen is not None:
            return seen
        return _submit(folder, ticket, route, env, stdin, request.get("cwd"), guard)
    except Exception as exc:  # noqa: BLE001 -- the type only: a message may quote the environment
        print(f"[foreign_hook] {type(exc).__name__}", file=sys.stderr)
        # With a ticket recorded, the script may have started.
        try:
            claimed = (_ticket_folder() / ticket).exists()
        except OSError:
            claimed = False
        return _reply("lost" if claimed else "not_started", guard=guard)


def _submit(folder: Path, ticket: str, route: tuple, env: dict, stdin: str, cwd, guard: bool) -> dict:
    interpreter, script, args = route
    env = {str(k): str(v) for k, v in env.items()}
    event = json.loads(stdin)
    if not isinstance(event, dict):
        return _reply("not_started", guard=guard)
    cwd = cwd if isinstance(cwd, str) and cwd else str(event.get("cwd") or "")
    project = env.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or cwd
    if not cwd or not isinstance(project, str):
        return _reply("not_started", guard=guard)
    event_name = str(event.get("hook_event_name") or "")
    found = registrations.lookup(
        event_name, script, env, Path(project), subject=matcher_subject(event)
    )
    if found.status == registrations.REMOVED:
        if guard:
            return _reply("not_started", guard=True)
        message = f"coordinator: hook {script} is no longer registered; nothing ran."
        return _reply("done", 0, (json.dumps({"systemMessage": message}) + "\n").encode("utf-8"))
    if found.status != registrations.FOUND or found.registration is None or found.command is None:
        op_row_fields.attach(unregistered=script)
        return _reply("not_started", guard=guard)

    registration, command = found.registration, found.command
    plugin_root = registration.plugin_root
    if plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    if not os.path.isfile(command.script):
        return _reply("not_started", guard=guard)
    root = str(registration.owner_root)
    mode = {"lane": registrations.GUARD_LANE, "guard": True} if guard else {}
    if not _claim(folder, ticket, f"{root}\n{registrations.GUARD_LANE}" if guard else root):
        return _recorded(folder, ticket, guard) or _reply("running", guard=guard)
    answer = foreign_hook_host.submit(
        root,
        interpreter,
        command.script,
        args,
        stdin.encode("utf-8"),
        env,
        cwd,
        registration.timeout,
        ticket,
        **mode,
    )
    if answer.started_host:
        op_row_fields.attach(started_host=True)
    if answer.state == "not_started":
        with open(folder / ticket, "a", encoding="utf-8") as handle:
            handle.write((_QUEUED if _waited_out(answer) else "") + _NOT_STARTED)
    return _from_answer(answer, guard)


def _hosted_lane(registration: registrations.Registration) -> Optional[str]:
    """The lane a call of this registration reaches a host in, or None when none ever does."""
    lane = registrations.route_lane(registration)
    if lane != registrations.GUARD_LANE:
        return lane
    timeout = registration.timeout
    if timeout is None:
        timeout = foreign_hook_host._EVENT_TIMEOUTS.get(registration.event, foreign_hook_host._DEFAULT_TIMEOUT)
    return lane if timeout >= foreign_hook_host._GUARD_MIN_TIMEOUT else None


def warm_hosts(payload: dict) -> dict:
    """Start the host of every root, interpreter and lane that a route registration is hosted in, and
    both script-leg lanes of the coordinator plugin root, without waiting; answers nothing."""
    sent = payload.get("env")
    env = plugin_script_legs.caller_env(payload)
    project = env.get("CLAUDE_PROJECT_DIR") if isinstance(sent, dict) else None
    project = project or payload.get("cwd")
    if not isinstance(project, str) or not project or not foreign_hook_host._in_warm_engine():
        return no_advisory()
    hosts: dict = {}
    for registration, command in registrations.route_registrations(env, Path(project)):
        lane = _hosted_lane(registration)
        if lane is None:
            continue
        key = (str(registration.owner_root), command.interpreter, lane)
        hosts.setdefault(key, []).append(command.script)
    started = plugin_script_legs.start_lanes(payload)
    for (root, interpreter, lane), scripts in hosts.items():
        try:
            started = foreign_hook_host.start_host(root, interpreter, env, scripts, lane=lane) or started
        except Exception as exc:  # noqa: BLE001 -- one root's host never blocks another's
            print(f"[foreign_hook] no host for {root}: {type(exc).__name__}", file=sys.stderr)
    if started:
        op_row_fields.attach(started_host=True)
    return no_advisory()


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return foreign_hook(payload)


@register_op(WARM_OP_NAME)
def _warm_handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return warm_hosts(payload)
