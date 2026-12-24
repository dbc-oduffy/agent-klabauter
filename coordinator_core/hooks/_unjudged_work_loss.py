"""Shell commands that destroy uncommitted work, for a reply that carries no guard verdict. Only the engine can
see what is uncommitted, and asking again gets a real answer.

external-constraint: DR-402 lets a call proceed when its guard gave no verdict, except where a guard against
unrecoverable loss says so at its own site; this is that site, for `git reset --hard` and a forced `git clean`,
and only when the engine was reached (`residency.answers_for_engine`; state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md). With the
engine down or its imports broken they proceed, since a refusal would block the repair and a retry could not help.
Keep it apart from `_irreversible_shapes._IRREVERSIBLE`, which serves that case. Stdlib only.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Iterator, List, Optional, Tuple

from coordinator_core.protected_rm_target import _PS_HOSTS, _as_judged, _nested_command, _quoted_segments, _verb_and_args

REFUSAL = "The guard gave no verdict in time; this can destroy uncommitted work. Run it again."
WORKER_LOST = "The guard's worker stopped before it gave a verdict; this can destroy uncommitted work. Run it again."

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


def _flags(args: List[str], value_letters: str = "") -> Tuple[set, List[str]]:
    """(single letters and long names given as options, the other words). A value letter ends its cluster; where
    nothing follows it, the next word is its value."""
    given: set = set()
    words: List[str] = []
    value = False
    for i, arg in enumerate(args):
        if value:
            value = False
            continue
        if arg == "--":
            words += args[i + 1:]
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
        else:
            words.append(arg)
    return given, words


def _has(given: set, letter: str, name: str) -> bool:
    """git also takes an unambiguous start of a long option."""
    return letter in given or any(len(g) > 2 and name.startswith(g) for g in given)


def form_of(command: Any, powershell: bool = False) -> Optional[Tuple[str, bool]]:
    """(the form's name, whether it is refused without a verdict) of the first command here that destroys
    uncommitted work, a refused one first; else None. The others are only counted."""
    if not isinstance(command, str) or "git" not in command.lower():
        return None
    counted = None
    for sub, args in _git_calls(command, powershell):
        given, words = _flags(args, "e" if sub == "clean" else "")
        if sub == "reset" and _has(given, "", "--hard"):
            return "git reset --hard", True
        if sub == "clean" and _has(given, "f", "--force") and not _has(given, "n", "--dry-run"):
            return "git clean -f", True
        whole = any(w.rstrip("/\\") == "." for w in words)
        if sub == "checkout" and (whole or _has(given, "f", "--force")):
            counted = "git checkout -f" if _has(given, "f", "--force") else "git checkout -- ."
        elif sub == "restore" and whole and (not _has(given, "S", "--staged") or _has(given, "W", "--worktree")):
            counted = "git restore ."
    return (counted, False) if counted else None


def refusal(payload: dict) -> Optional[str]:
    """`REFUSAL` for a shell payload of a refused form that carries no override, else None. Counts nothing."""
    tool_input, env = payload.get("tool_input"), payload.get("env")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    form, refused = form_of(command, payload.get("tool_name") == "PowerShell") or ("", False)
    env = env if isinstance(env, dict) else os.environ
    return REFUSAL if refused and not any(env.get(name) == "1" for name in _OVERRIDES[form]) else None


#: (session, folder, command) of each refusal still waiting for its retry, oldest first.
_waiting: dict = {}
_waiting_lock = threading.Lock()
_WAITING_MAX = 256


#: What became of a question: a verdict; none in time; its worker died or was recycled while judging; or the
#: answer broke, where asking again would meet the same break.
JUDGED, LATE, LOST, BROKEN = "judged", "late", "worker-lost", "broken"


def settle(payload: Any, env: Any, state: str) -> Tuple[Optional[str], Optional[str], str]:
    """(the refusal, the event to count, the form) for the reply to a PreToolUse shell question.
    Events: `refused`, `retry-refused`, both with `worker-lost-` in front where that was the cause;
    `retry-judged`; `broken-allowed`; and `allowed` for an override or a form that is only counted."""
    judged = state == JUDGED
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return None, None, ""
    if payload.get("tool_name") not in ("Bash", "PowerShell") or not isinstance(payload.get("tool_input"), dict):
        return None, None, ""
    command = payload["tool_input"].get("command")
    if judged and not _waiting:
        return None, None, ""
    form, refused = form_of(command, payload["tool_name"] == "PowerShell") or ("", False)
    if not form:
        return None, None, ""
    if state == BROKEN:
        return None, "broken-allowed", form
    key = (payload.get("session_id"), payload.get("cwd"), command)
    with _waiting_lock:
        again = _waiting.pop(key, None) is not None
        if judged:
            return None, "retry-judged" if again else None, form
        env = payload["env"] if isinstance(payload.get("env"), dict) else env if isinstance(env, dict) else {}
        if not refused or any(env.get(name) == "1" for name in _OVERRIDES[form]):
            return None, "allowed", form
        while len(_waiting) >= _WAITING_MAX:
            _waiting.pop(next(iter(_waiting)))
        _waiting[key] = True
    event = "retry-refused" if again else "refused"
    return (WORKER_LOST, f"worker-lost-{event}", form) if state == LOST else (REFUSAL, event, form)
