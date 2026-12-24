"""Shell commands that destroy uncommitted work, for a reply that carries no guard verdict. Only the engine can
see what is uncommitted, and asking again gets a real answer.

external-constraint: DR-402 lets a call proceed when its guard gave no verdict, except where a guard against
unrecoverable loss says so at its own site; this is that site, for `git reset --hard` and a forced `git clean`,
and only when the engine was reached (state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md). With the
engine down or its imports broken they proceed, since a refusal would block the repair and a retry could not help.
Keep it apart from `_irreversible_shapes._IRREVERSIBLE`, which serves that case. Stdlib only.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterator, List, Optional, Tuple

from coordinator_core.protected_rm_target import _PS_HOSTS, _as_judged, _nested_command, _quoted_segments, _verb_and_args

REFUSAL = "The guard gave no verdict in time; this can destroy uncommitted work. Run it again."

_OVERRIDES = {
    "git reset --hard": ("COORDINATOR_ALLOW_ORPHAN", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    "git clean -f": ("COORDINATOR_OVERRIDE_GIT_CLEAN",),
}
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env"}
)
#: A longer command is not read, so it passes without a verdict: reading takes time the caller no longer has.
_MAX_COMMAND = 65536
_HERE_STRING_RE = re.compile(r"""@(['"])[ \t]*\r?\n.*?\n\1@""", re.S)


def _closing(text: str, i: int) -> int:
    """Index of the `)` that closes a `$(` whose body starts at `i`, or the end of `text`."""
    depth, quote = 1, ""
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 1
        elif quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c in "()":
            depth += 1 if c == "(" else -1
            if not depth:
                break
        i += 1
    return min(i, len(text))


def _substituted(text: str, powershell: bool) -> List[str]:
    """The commands `text` runs inside `$(...)` or, in a POSIX shell, backticks; both run in double quotes too."""
    found: List[str] = []
    escape, quote, i = "`" if powershell else "\\", "", 0
    while i < len(text):
        c = text[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == escape:
            i += 1
        elif c == "`" or text.startswith("$(", i):
            start = i + (1 if c == "`" else 2)
            end = text.find("`", start) if c == "`" else _closing(text, start)
            if end < 0:
                break
            found.append(text[start:end])
            i = end
        elif c == '"':
            quote = "" if quote else c
        elif c == "'" and not quote:
            quote = c
        elif c == "#" and not quote and (i == 0 or text[i - 1] in " \t\n;&|("):
            i = text.find("\n", i)
            if i < 0:
                break
        i += 1
    return found


def commands(command: Any, powershell: bool = False, depth: int = 0) -> Iterator[Tuple[str, List[str]]]:
    """(lower-cased verb, its arguments) of every command `command` runs. Quoted text is no command, except where
    the shell runs it: a substitution, or the script handed to another shell."""
    if not isinstance(command, str) or len(command) > _MAX_COMMAND:
        return
    text = command
    if powershell:
        text = _HERE_STRING_RE.sub("''", text)
        text = re.sub(r"`\r?\n", " ", text).replace('`"', "")
    text = _as_judged(text)
    if depth < 4:
        for inner in _substituted(text, powershell):
            yield from commands(inner, powershell, depth + 1)
    for words in _quoted_segments(text):
        verb, args = _verb_and_args(words)
        nested = _nested_command(verb, args) if depth < 4 else None
        if nested:
            yield from commands(nested, verb in _PS_HOSTS, depth + 1)
        if verb:
            yield verb, args


def _git_calls(command: str, powershell: bool) -> Iterator[Tuple[str, List[str]]]:
    """(subcommand, its arguments) of every git command `command` runs."""
    for verb, args in commands(command, powershell):
        if verb != "git":
            continue
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
        if i < len(args):
            yield args[i], args[i + 1:]


def _flags(args: List[str], value_letters: str = "") -> set:
    """Single letters and long names given as options. A value letter ends its cluster; where nothing follows it,
    the next word is its value."""
    given: set = set()
    value = False
    for arg in args:
        if value:
            value = False
            continue
        if arg == "--":
            break
        if arg.startswith("-"):
            arg = arg.split(">", 1)[0]
        if arg.startswith("--"):
            given.add(arg.split("=", 1)[0])
            value = "e" in value_letters and len(arg) > 3 and "--exclude".startswith(arg)
        elif arg.startswith("-"):
            for at, letter in enumerate(arg[1:], 2):
                given.add(letter)
                if letter in value_letters:
                    value = at == len(arg)
                    break
    return given


def _has(given: set, letter: str, name: str) -> bool:
    """git also takes an unambiguous start of a long option."""
    return letter in given or any(len(g) > 4 and name.startswith(g) for g in given)


def form_of(command: Any, powershell: bool = False) -> Optional[str]:
    """The name of the first command here that destroys uncommitted work, else None."""
    if not isinstance(command, str) or "git" not in command.lower():
        return None
    for sub, args in _git_calls(command, powershell):
        given = _flags(args, "e" if sub == "clean" else "")
        if sub == "reset" and _has(given, "", "--hard"):
            return "git reset --hard"
        if sub == "clean" and _has(given, "f", "--force") and not _has(given, "n", "--dry-run"):
            return "git clean -f"
    return None


def refusal(payload: dict) -> Optional[str]:
    """`REFUSAL` for a shell payload that destroys uncommitted work and carries no override, else None."""
    tool_input, env = payload.get("tool_input"), payload.get("env")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    form = form_of(command, payload.get("tool_name") == "PowerShell")
    env = env if isinstance(env, dict) else os.environ
    return REFUSAL if form and not any(env.get(name) == "1" for name in _OVERRIDES[form]) else None
