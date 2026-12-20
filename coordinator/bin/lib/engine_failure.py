"""engine_failure -- one typed cause and one renderer for a command-line route that could not reach the engine.

stdlib only, no spawn, import-safe with no engine. `coordinator_core/engine_failure.py` is a
byte-identical copy (neither side can import the other when one is missing); a test pins it.

`classify(exc)` follows `__cause__` to the first classifiable exception and returns a cause.
`message(tool, exc, *, effect, cause=None)` renders what did not run, why, the effect and the action;
the full exception goes to `state/engine-unreachable.log` under the settings home, one row per call.
An op's own error or refusal is not engine detail: a handler that also catches those keeps printing them.
"""
from __future__ import annotations

import os
import sys
import time
import traceback
from typing import Iterator

MARKER = "engine route:"

NOT_GIT_PROJECT = "not_git_project"
NOT_FOUND = "not_found"
BROKEN_OR_OLD = "broken_or_old"
TIMED_OUT = "timed_out"
BLOCKED = "blocked"
RAN_SLOWER = "ran_slower"
INDETERMINATE = "indeterminate"
REPORTED_ERROR = "reported_error"

CAUSES = (
    NOT_GIT_PROJECT,
    NOT_FOUND,
    BROKEN_OR_OLD,
    TIMED_OUT,
    BLOCKED,
    RAN_SLOWER,
    INDETERMINATE,
    REPORTED_ERROR,
)

EFFECT_NOT_RUN = "not_run"
EFFECT_RAN_SLOWER = "ran_slower"
EFFECT_MAY_HAVE_COMPLETED = "may_have_completed"

LOG_RELATIVE = "state/engine-unreachable.log"
LOG_NAME = "<settings-home>/" + LOG_RELATIVE
LOG_MAX_BYTES = 1_000_000

_CLASS_NAME_CAUSE = {
    "_RegistryReadTimeout": TIMED_OUT,
    "ProvenanceDivergenceError": BROKEN_OR_OLD,
    "StaleEngineImportError": BROKEN_OR_OLD,
    "SandboxedSpawnRefused": BLOCKED,
    "WarmDispatchIndeterminate": INDETERMINATE,
    "SpawnIndeterminate": INDETERMINATE,
}

_DEFAULT_SEARCHED = (
    "COORDINATOR_ENGINE_ROOT, the settings-home pointer file, the repos.agent_klabauter "
    "registry key and this script's own checkout"
)

_WHAT = {
    NOT_GIT_PROJECT: "{tool} did not run",
    NOT_FOUND: "{tool} did not run",
    BROKEN_OR_OLD: "{tool} did not run",
    TIMED_OUT: "{tool} did not get an answer",
    BLOCKED: "{tool} did not run",
    RAN_SLOWER: "{tool} ran by the slower route",
    INDETERMINATE: "{tool} was sent but never answered",
    REPORTED_ERROR: "{tool} did not complete",
}

_WHY = {
    NOT_GIT_PROJECT: "the working folder is not inside a git project",
    NOT_FOUND: "the coordinator engine was not found (looked at: {searched})",
    BROKEN_OR_OLD: "the coordinator engine was found but is broken or too old",
    TIMED_OUT: "the coordinator engine did not answer in time",
    BLOCKED: "the sandbox denied the connection to the coordinator engine",
    RAN_SLOWER: "the warm engine could not be reached, so a fresh process served the call",
    INDETERMINATE: "the engine took the request and the reply never came back",
    REPORTED_ERROR: "the engine route failed for a reason that fits no known class",
}

_ACTION = {
    NOT_GIT_PROJECT: "Run it from inside a git repository.",
    NOT_FOUND: (
        "Run `python3 <engine repo>/scripts/setup.py` (cloud: `python3 <engine repo>/scripts/cloud_setup.py`), "
        "or set COORDINATOR_ENGINE_ROOT to the engine folder."
    ),
    BROKEN_OR_OLD: "Update the coordinator plugin and restart the session.",
    TIMED_OUT: "Retry once; check state first if the call writes.",
    BLOCKED: "Run it outside the sandbox or allow the engine connection.",
    RAN_SLOWER: "If it repeats, restart the warm engine.",
    INDETERMINATE: "Check the result before re-running; the call may have completed.",
    REPORTED_ERROR: "Read the log row and retry; report it if it repeats.",
}

_EFFECT_TEXT = {
    EFFECT_NOT_RUN: "The work did not run.",
    EFFECT_RAN_SLOWER: "The work ran and finished.",
    EFFECT_MAY_HAVE_COMPLETED: "The work may have completed.",
}


def _chain(exc) -> "Iterator[BaseException]":
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = getattr(exc, "__cause__", None)


def _classify_one(exc: BaseException) -> "str | None":
    declared = getattr(exc, "cause", None)
    if declared in CAUSES:
        return declared
    named = _CLASS_NAME_CAUSE.get(type(exc).__name__)
    if named:
        return named
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutExpired":
        return TIMED_OUT
    if isinstance(exc, ImportError):
        return BROKEN_OR_OLD
    return None


def classify(exc) -> str:
    """Cause of `exc`: the first classifiable exception along `__cause__`, else `reported_error`.

    A `str` or None (a detail string) is `reported_error`. Never matches prose.
    """
    for link in _chain(exc if isinstance(exc, BaseException) else None):
        found = _classify_one(link)
        if found:
            return found
    return REPORTED_ERROR


def _settings_home() -> str:
    base = os.environ.get("CLAUDE_HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
    new = os.path.join(base, ".agent-coordinator-settings")
    legacy = os.path.join(base, ".coordinator-claude-settings")
    home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if not home or (
        os.path.exists(new)
        and os.path.normcase(os.path.normpath(home)) == os.path.normcase(os.path.normpath(legacy))
    ):
        home = legacy if os.path.exists(legacy) and not os.path.exists(new) else new
    return home


def _searched(exc) -> str:
    for link in _chain(exc if isinstance(exc, BaseException) else None):
        text = getattr(link, "searched", None)
        if isinstance(text, str) and text:
            return text
    return _DEFAULT_SEARCHED


def _detail_text(exc) -> str:
    if exc is None:
        return ""
    if isinstance(exc, BaseException):
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return text.strip()
    return str(exc)


def _trim(path: str) -> None:
    if os.path.getsize(path) <= LOG_MAX_BYTES:
        return
    with open(path, "rb") as fh:
        fh.seek(-(LOG_MAX_BYTES // 2), os.SEEK_END)
        tail = fh.read()
    nl = tail.find(b"\n")
    tail = tail[nl + 1 :] if nl >= 0 else tail
    with open(path, "wb") as fh:
        fh.write(tail)


def write_log(tool: str, cause: str, exc) -> bool:
    """Append one row (full detail, newlines escaped) to the engine-unreachable log; False when it could not be written."""
    try:
        path = os.path.join(_settings_home(), *LOG_RELATIVE.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        detail = _detail_text(exc).replace("\\", "\\\\").replace("\r", "").replace("\n", "\\n")
        row = "%s\ttool=%s\tcause=%s\t%s\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            tool,
            cause,
            detail,
        )
        with open(path, "ab") as fh:
            fh.write(row.encode("utf-8", "replace"))
        _trim(path)
        return True
    except Exception:
        return False


def is_engine_failure(exc) -> bool:
    """True when `exc` classifies as an engine-route cause, so an op's own error is never replaced by generic text."""
    return classify(exc) != REPORTED_ERROR


def _may_have_completed(exc) -> bool:
    return any(getattr(link, "may_have_completed", False) is True for link in _chain(exc if isinstance(exc, BaseException) else None))


def message(tool: str, exc, *, effect: str, cause: str | None = None, log: bool = True) -> str:
    """Render what did not run, why, the effect on the work and what to do; log the detail.

    `effect` is EFFECT_NOT_RUN, EFFECT_RAN_SLOWER, EFFECT_MAY_HAVE_COMPLETED or a short fact sentence;
    an indeterminate cause or an exception with `may_have_completed` true always says the work may have completed. The raw exception is never in the text.
    `log=False` writes no log row and prints no `Detail:` line (a check-only run writes nothing).
    """
    resolved = cause if cause in CAUSES else classify(exc)
    if resolved == INDETERMINATE or _may_have_completed(exc):
        effect = EFFECT_MAY_HAVE_COMPLETED
    effect_text = _EFFECT_TEXT.get(effect, effect)
    what = _WHAT[resolved].format(tool=tool)
    action = _ACTION[resolved]
    if effect == EFFECT_MAY_HAVE_COMPLETED and resolved != INDETERMINATE:
        what = _WHAT[REPORTED_ERROR].format(tool=tool)
        action = "Check the result before re-running. " + action
    lines = [
        "%s %s because %s." % (MARKER, what, _WHY[resolved].format(searched=_searched(exc))),
        effect_text,
        action,
    ]
    if log and write_log(tool, resolved, exc):
        lines.append("Detail: %s" % LOG_NAME)
    return "\n".join(lines)


def _is_engine_miss(exc: BaseException) -> bool:
    if type(exc).__name__ == "_EngineRootError" or type(exc).__name__ in _CLASS_NAME_CAUSE:
        return True
    if isinstance(exc, ImportError):
        name = getattr(exc, "name", None) or ""
        return name == "coordinator_core" or name.startswith("coordinator_core.")
    return False


def install_excepthook() -> None:
    """Print `message` for an uncaught engine miss instead of a traceback; idempotent, exit code stays 1.

    Installs nothing when the script is hook-run.py. Every other exception, and any failure inside
    the hook, goes to the previous hook.
    """
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.basename(argv0) == "hook-run.py":
        return
    previous = sys.excepthook
    if getattr(previous, "_engine_failure_hook", False):
        return

    def _hook(exc_type, exc, tb) -> None:
        try:
            if exc is not None and _is_engine_miss(exc):
                tool = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "command"
                never_ran = type(exc).__name__ in ("_EngineRootError", "_RegistryReadTimeout")
                text = message(tool, exc, effect=EFFECT_NOT_RUN if never_ran else EFFECT_MAY_HAVE_COMPLETED)
                sys.stderr.write(text + "\n")
                return
        except Exception:
            pass
        previous(exc_type, exc, tb)

    _hook._engine_failure_hook = True
    sys.excepthook = _hook
