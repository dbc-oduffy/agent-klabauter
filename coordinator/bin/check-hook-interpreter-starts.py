#!/usr/bin/env python3
"""check-hook-interpreter-starts.py: fail on a per-tool-call hook that starts an interpreter.

Usage: check-hook-interpreter-starts.py [--home <claude config dir>] [--project <project root>]

Reads the user, project and managed settings and every enabled plugin's hooks. Judges
PreToolUse, PostToolUse and PostToolUseFailure for interpreter starts, and every event for a row
with `onFailure: block` that names several scripts. Exit 0: every source read and none found. Exit 1:
findings. Exit 2: a source could not be read (findings from the others still print).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from coordinator_core.hook_registrations import InterpreterCall, Registration

_ENGINE_ROOT = Path(__file__).resolve().parents[2]

_PER_TOOL_CALL = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def _bootstrap() -> None:
    """Put this checkout's engine on sys.path and bind the names the check takes from it."""
    global GUARD_LANE, SourceError, _route_commands, claude_config_dir, interpreter_call, iter_registrations
    global route_lane, settings_home
    if str(_ENGINE_ROOT) not in sys.path:
        sys.path.insert(0, str(_ENGINE_ROOT))
    from coordinator_core._settings_home import claude_config_dir, settings_home
    from coordinator_core.hook_registrations import (
        GUARD_LANE,
        SourceError,
        _route_commands,
        interpreter_call,
        iter_registrations,
        route_lane,
    )


def _default_project_root() -> Path:
    declared = os.environ.get("CLAUDE_PROJECT_DIR")
    if declared:
        return Path(declared)
    cwd = Path.cwd()
    return next((d for d in (cwd, *cwd.parents) if (d / ".git").exists()), cwd)


def _word(text: str) -> str:
    return f'"{text}"' if any(c.isspace() or c in ";&|()" for c in text) else text


def _replacement(call: InterpreterCall) -> str:
    python_only = "none: hooks.foreign_hook runs Python scripts only"
    script = call.script
    if script is None or not script.lower().endswith(".py"):
        return python_only
    route = f'"{(settings_home() / "bin" / "hook-run").as_posix()}" --stdin-hook hooks.foreign_hook'
    if call.head == script:
        return f'{route} "{script}"'
    name = call.head.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not (name.startswith("python") or name in ("py", "py.exe")):
        return python_only
    if call.options:
        return "none: hooks.foreign_hook cannot carry interpreter options"
    return " ".join([route, "--", _word(call.head), f'"{script}"', *map(_word, call.args)])


def _undeclared_route(item: Registration) -> bool:
    """True for a `hooks.foreign_hook` line with neither `--advisory` among the door's own arguments
    nor a `--repeatable` that the door counts."""
    words = " ".join((item.command, *(item.args or ()))).split()
    for index, word in enumerate(words):
        if word.strip("\"'") == "hooks.foreign_hook":
            return "--advisory" not in words[:index] and route_lane(item) != GUARD_LANE
    return False


def _print_row(item: Registration) -> None:
    command = item.command if item.args is None else " ".join((item.command, *item.args))
    print(f"{item.source}")
    print(f"  event: {item.event}  matcher: {item.matcher or '*'}")
    print(f"  command: {command}")


def main(argv: list[str] | None = None) -> int:
    _bootstrap()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, help="Claude config directory (default: ~/.claude)")
    parser.add_argument("--project", type=Path, help="project root (default: CLAUDE_PROJECT_DIR, else the cwd's repo)")
    args = parser.parse_args(argv)
    home = args.home or claude_config_dir()
    project = args.project or _default_project_root()

    findings = 0
    unread = 0
    unblockable = 0
    for item in iter_registrations(home, project):
        if isinstance(item, SourceError):
            unread += 1
            print(f"unreadable: {item.source}: {item.message}", file=sys.stderr)
            continue
        if item.on_failure == "block" and len(scripts := _route_commands(item)) > 1:
            unblockable += 1
            _print_row(item)
            print(f"  onFailure: block names {len(scripts)} scripts; a failed one is hidden, so name exactly one")
        if item.event not in _PER_TOOL_CALL:
            continue
        call = interpreter_call(item)
        if call is None:
            if _undeclared_route(item):
                print(
                    f"info: {item.source}: {item.event} {item.matcher or '*'}: "
                    "no --advisory and no trailing --repeatable, starts directly"
                )
            continue
        findings += 1
        _print_row(item)
        print(f"  replacement: {_replacement(call)}")

    several = f", {unblockable} onFailure: block row(s) with several scripts" if unblockable else ""
    print(f"check-hook-interpreter-starts: {findings} interpreter-starting hook(s){several}, {unread} unreadable source(s)")
    if unread:
        return 2
    return 1 if findings or unblockable else 0


if __name__ == "__main__":
    sys.exit(main())
