"""hooks.foreign_hook and hooks.foreign_hook_warm: another plugin's or repo's Python hook, answered
through a plugin hook host instead of one interpreter start per call.

The native door is the only caller of `hooks.foreign_hook`. It sends the ticket it made, the command
words, the event and its caller's whole environment, and starts the command itself unless this op
answers that a host has the call. The environment goes to the host and nowhere else: it is never put
in a log, a row, a file or an error text. The verdict is the script's own, so this module is no engine
guard: it binds no guard name or class and applies no guard level.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core import hook_registrations as registrations
from coordinator_core._hook_envelope import no_advisory, payload_of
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

_last_sweep = 0.0


def _reply(state: str, code: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> dict:
    """Contract: the door's reply shape. `state` is `done`, `running`, `not_started` or `lost`."""
    return {
        "state": state,
        "exit_code": code,
        "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"),
    }


def _from_answer(answer) -> dict:
    if answer.state == "done":
        return _reply("done", answer.code or 0, answer.stdout, answer.stderr)
    return _reply(answer.state)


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


def _recorded(folder: Path, ticket: str) -> Optional[dict]:
    """The answer to a repeated ask, or None when no ask of this ticket was recorded."""
    try:
        record = (folder / ticket).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if record.endswith(_NOT_STARTED):
        return _reply("not_started")
    if not record:
        return _reply("running")
    return _from_answer(foreign_hook_host.result(record, ticket))


def _claim(folder: Path, ticket: str, root: str) -> bool:
    """Record the ticket before any host sees it. False when another ask already holds it."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sweep(folder)
    try:
        fd = os.open(folder / ticket, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(root)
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
    caller's whole environment), `cwd` and `stdin` (the event as received). Answers `_reply`'s shape;
    `not_started` means the script has not run and never will under this ticket."""
    ticket, words, env, stdin = (request.get(k) for k in ("ticket", "words", "env", "stdin"))
    if not (
        isinstance(ticket, str) and _TICKET.match(ticket)
        and isinstance(words, list) and all(isinstance(w, str) for w in words)
        and isinstance(env, dict) and isinstance(stdin, str)
    ):
        return _reply("not_started")
    route = _route(words)
    if route is None or not foreign_hook_host._in_warm_engine():
        return _reply("not_started")
    try:
        folder = _ticket_folder()
        seen = _recorded(folder, ticket)
        if seen is not None:
            return seen
        return _submit(folder, ticket, route, env, stdin, request.get("cwd"))
    except Exception as exc:  # noqa: BLE001 -- the type only: a message may quote the environment
        print(f"[foreign_hook] {type(exc).__name__}", file=sys.stderr)
        # With a ticket recorded, the script may have started.
        try:
            claimed = (_ticket_folder() / ticket).exists()
        except OSError:
            claimed = False
        return _reply("lost" if claimed else "not_started")


def _submit(folder: Path, ticket: str, route: tuple, env: dict, stdin: str, cwd) -> dict:
    interpreter, script, args = route
    env = {str(k): str(v) for k, v in env.items()}
    event = json.loads(stdin)
    if not isinstance(event, dict):
        return _reply("not_started")
    cwd = cwd if isinstance(cwd, str) and cwd else str(event.get("cwd") or "")
    project = env.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or cwd
    if not cwd or not isinstance(project, str):
        return _reply("not_started")
    event_name = str(event.get("hook_event_name") or "")
    found = registrations.lookup(
        event_name, script, env, Path(project), subject=matcher_subject(event)
    )
    if found.status == registrations.REMOVED:
        message = f"coordinator: hook {script} is no longer registered; nothing ran."
        return _reply("done", 0, (json.dumps({"systemMessage": message}) + "\n").encode("utf-8"))
    if found.status != registrations.FOUND:
        op_row_fields.attach(unregistered=script)
        return _reply("not_started")

    registration, command = found.registration, found.command
    plugin_root = registration.plugin_root
    if plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    if not os.path.isfile(command.script):
        return _reply("not_started")  # the door starts it, and it ends as a direct start does
    root = str(registration.owner_root)
    if not _claim(folder, ticket, root):
        return _recorded(folder, ticket) or _reply("running")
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
    )
    if answer.started_host:
        op_row_fields.attach(started_host=True)
    if answer.state == "not_started":
        with open(folder / ticket, "a", encoding="utf-8") as handle:
            handle.write(_NOT_STARTED)
    return _from_answer(answer)


def warm_hosts(payload: dict) -> dict:
    """Start the host of every root and interpreter that registers the route, without waiting;
    answers nothing."""
    sent = payload.get("env")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    if isinstance(sent, dict):
        env.update({k: v for k, v in sent.items() if isinstance(v, str) and v})
    project = env.get("CLAUDE_PROJECT_DIR") if isinstance(sent, dict) else None
    project = project or payload.get("cwd")
    if not isinstance(project, str) or not project or not foreign_hook_host._in_warm_engine():
        return no_advisory()
    hosts: dict = {}
    for registration, command in registrations.route_registrations(env, Path(project)):
        key = (str(registration.owner_root), command.interpreter)
        hosts.setdefault(key, []).append(command.script)
    started = False
    for (root, interpreter), scripts in hosts.items():
        try:
            started = foreign_hook_host.start_host(root, interpreter, env, scripts) or started
        except Exception as exc:  # noqa: BLE001 -- one root's host never blocks another's
            print(f"[foreign_hook] no host for {root}: {type(exc).__name__}", file=sys.stderr)
    if started:
        op_row_fields.attach(started_host=True)
    return no_advisory()


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    return foreign_hook(params if isinstance(params, dict) else {})


@register_op(WARM_OP_NAME)
def _warm_handler(params: dict, repo_root=None) -> dict:
    return warm_hosts(payload_of(params))
