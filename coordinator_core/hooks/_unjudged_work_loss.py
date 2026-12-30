"""Shell commands that destroy uncommitted work, for a reply that carries no guard verdict. Only the engine can
see what is uncommitted, and asking again gets a real answer.

external-constraint: DR-402 lets a call proceed when its guard gave no verdict, except where a guard against
unrecoverable loss says so at its own site; this is that site, for the forms of `_OVERRIDES`, and only when the
engine was reached (`residency.answers_for_engine`; state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md,
state/apm-rulings/2026-12-24-forced-checkout-without-verdict.md, 2026-12-24-recursive-delete-late-answer.md). With the
engine down or its imports broken they proceed, since a refusal would block the repair and a retry could not help.
Keep it apart from `_irreversible_shapes._IRREVERSIBLE`, which serves that case. Stdlib only.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Iterator, List, Optional, Tuple

from coordinator_core.protected_rm_target import (
    _PS_HOSTS, _as_judged, _nested_command, _quoted_segments, _verb_and_args, repository_target,
)

REFUSAL = "The guard gave no verdict in time; this can destroy uncommitted work. Run it again."
WORKER_LOST = "The guard's worker stopped before it gave a verdict; this can destroy uncommitted work. Run it again."

#: Every refusal for a late answer starts with it.
LATE_START = "The guard gave no verdict in time"
DELETE_REFUSAL = (
    "The guard gave no verdict in time on '%.300s', which is inside a git repository; untracked files there cannot be "
    "restored. Run it again. If you named many folders, name fewer per command."
)
DELETE_WORKER_LOST = (
    "The guard's worker stopped before it gave a verdict on '%.300s', which is inside a git repository; untracked files "
    "there cannot be restored. Run it again."
)
BARE_REFUSAL = (
    "The guard gave no verdict in time on '%.300s', which holds the history of a git repository; it cannot be restored. "
    "Run it again."
)
BARE_WORKER_LOST = (
    "The guard's worker stopped before it gave a verdict on '%.300s', which holds the history of a git repository; it cannot "
    "be restored. Run it again."
)
#: A recursive delete of something in a git repository or a bare one, or of a folder that holds one
#: (`protected_rm_target.repository_target`).
DELETE = "recursive delete"

_OVERRIDES = {
    DELETE: ("COORDINATOR_ALLOW_RM",),
    "git reset --hard": ("COORDINATOR_ALLOW_ORPHAN", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    "git clean -f": ("COORDINATOR_OVERRIDE_GIT_CLEAN",),
    "git checkout -f": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git checkout -- .": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git switch -f": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git restore .": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
}
#: The option letters of a subcommand that take a value.
_VALUE_LETTERS = {"clean": "e", "checkout": "bB", "switch": "cC", "restore": "s"}
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env"}
)
#: A longer command is not read, so it passes without a verdict: reading takes time the caller no longer has.
_MAX_COMMAND = 65536
#: `$x = <command>` runs the command.
_PS_ASSIGN_RE = re.compile(r"\$[\w:]+(?:[-+*/%]|\?\?)?=(.*)", re.S)
#: What may stand before a command in a POSIX shell besides what `_verb_and_args` skips.
_SH_LEADS = frozenset({")", "elif", "until"})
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


def _blocks_opened(text: str) -> str:
    """PowerShell `text` with a `;` for each brace of a script block, so that what stands in it reads as commands.
    A `{` after `$` or `@` (a name, a hashtable, `HEAD@{1}`) and quoted text stay."""
    if "{" not in text:
        return text
    out: List[str] = []
    blocks: List[bool] = []
    quote, i = "", 0
    while i < len(text):
        c = text[i]
        if c == "`" and quote != "'":
            out.append(text[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;{}()"):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        elif c == "{":
            blocks.append(i == 0 or text[i - 1] not in "$@")
            c = ";" if blocks[-1] else c
        elif c == "}" and blocks:
            c = ";" if blocks.pop() else c
        out.append(c)
        i += 1
    return "".join(out)


def _without_lead(words: List[str], powershell: bool) -> List[str]:
    """`words` from the command on, without the assignment or keyword before it."""
    if not powershell:
        if len(words) > 2 and words[0] == "function":
            return words[2:]
        while words and words[0] in _SH_LEADS:
            words = words[1:]
        return words
    while words:
        joined = words[0] + words[1] if len(words) > 1 and "=" not in words[0] else words[0]
        assign = _PS_ASSIGN_RE.fullmatch(joined)
        if assign is None:
            break
        words = [w for w in (assign[1], *words[1 if joined == words[0] else 2:]) if w]
        if words and re.search(r"\s", words[0]):
            return []  # a quoted string: a value, no command
    return words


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
    for words in _quoted_segments(_blocks_opened(text) if powershell else text):
        verb, args = _verb_and_args(_without_lead(words, powershell))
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
    """(single letters and long names given as options, `--` included, the other words). A value letter ends its
    cluster; where nothing follows it, the next word is its value."""
    given: set = set()
    words: List[str] = []
    value = False
    for i, arg in enumerate(args):
        if value:
            value = False
            continue
        if arg == "--":
            given.add(arg)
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


def form_of(command: Any, powershell: bool = False) -> Optional[str]:
    """The name, a key of `_OVERRIDES`, of the first command here that destroys uncommitted work, else None.
    invariant: nothing the engine passes by its text; a forced checkout after `--` touches the named paths only."""
    if not isinstance(command, str) or "git" not in command.lower():
        return None
    for sub, args in _git_calls(command, powershell):
        given, words = _flags(args, _VALUE_LETTERS.get(sub, ""))
        forced = _has(given, "f", "--force")
        whole = any(w.rstrip("/\\") == "." for w in words)
        if sub == "reset" and _has(given, "", "--hard"):
            return "git reset --hard"
        if sub == "clean" and forced and not _has(given, "n", "--dry-run"):
            return "git clean -f"
        if sub == "checkout" and whole:
            return "git checkout -- ."
        if sub == "checkout" and forced and "--" not in given:
            return "git checkout -f"
        if sub == "switch" and (forced or _has(given, "", "--discard-changes")):
            return "git switch -f"
        if sub == "restore" and whole and (not _has(given, "S", "--staged") or _has(given, "W", "--worktree")):
            return "git restore ."
    return None


def _loss(payload: dict, env: dict) -> Tuple[Optional[str], Optional[Tuple[str, bool]], bool]:
    """(the form, its `repository_target` where it is a delete, whether an override allows it) of the first command in a shell
    payload that destroys work and has no override, else of the first that has one, else (None, None, False)."""
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None, None, False
    form = form_of(command, payload.get("tool_name") == "PowerShell")
    if form and not any(env.get(name) == "1" for name in _OVERRIDES[form]):
        return form, None, False
    cwd = payload.get("cwd")
    target = repository_target(command, cwd if isinstance(cwd, str) else "")
    if target and env.get(_OVERRIDES[DELETE][0]) != "1":
        return DELETE, target, False
    return (form, None, True) if form else (DELETE, target, True) if target else (None, None, False)


def _said(form: str, target: Optional[Tuple[str, bool]], state: str) -> str:
    if form == DELETE and target:
        late, lost = (BARE_REFUSAL, BARE_WORKER_LOST) if target[1] else (DELETE_REFUSAL, DELETE_WORKER_LOST)
        return (lost if state == LOST else late) % target[0]
    return WORKER_LOST if state == LOST else REFUSAL


def destroys_work(payload: dict) -> bool:
    """Whether a shell payload runs a command this module refuses or, with an override, counts."""
    return _loss(payload, {})[0] is not None


def refusal(payload: dict) -> Optional[str]:
    """The refusal for a shell payload of a refused form that carries no override, else None. Counts nothing."""
    env = payload.get("env")
    form, target, allowed = _loss(payload, env if isinstance(env, dict) else os.environ)
    return _said(form, target, LATE) if form and not allowed else None


#: (session, folder, command) -> form of each refusal still waiting for its retry, oldest first.
_waiting: dict = {}
_waiting_lock = threading.Lock()
_WAITING_MAX = 256


#: What became of a question: a verdict; none in time; its worker died or was recycled while judging; or the
#: answer broke, where asking again would meet the same break.
JUDGED, LATE, LOST, BROKEN = "judged", "late", "worker-lost", "broken"


def settle(payload: Any, env: Any, state: str) -> Tuple[Optional[str], Optional[str], str]:
    """(the refusal, the event to count, the form) for the reply to a PreToolUse shell question.
    Events: `refused`, `retry-refused`, both with `worker-lost-` in front where that was the cause;
    `retry-judged`; `broken-allowed`; and `allowed` for an override."""
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return None, None, ""
    if payload.get("tool_name") not in ("Bash", "PowerShell") or not isinstance(payload.get("tool_input"), dict):
        return None, None, ""
    key = (payload.get("session_id"), payload.get("cwd"), payload["tool_input"].get("command"))
    if state == JUDGED:
        with _waiting_lock:
            form = _waiting.pop(key, None) if _waiting and isinstance(key[2], str) else None
        return None, "retry-judged" if form else None, form or ""
    env = payload["env"] if isinstance(payload.get("env"), dict) else env if isinstance(env, dict) else {}
    form, target, allowed = _loss(payload, env)
    if not form:
        return None, None, ""
    if state == BROKEN:
        return None, "broken-allowed", form
    with _waiting_lock:
        again = _waiting.pop(key, None) is not None
        if allowed:
            return None, "allowed", form
        while len(_waiting) >= _WAITING_MAX:
            _waiting.pop(next(iter(_waiting)))
        _waiting[key] = form
    event = "retry-refused" if again else "refused"
    return _said(form, target, state), f"worker-lost-{event}" if state == LOST else event, form
