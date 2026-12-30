"""coordinator_core.bash_guards.guard_background_suite_mutex -- runs a
`with-suite-mutex` call (a run or `--wait`) and any non-scoped heavy-class
command as a background task, prompt-free.

A suite run or a queue wait takes minutes; in the foreground it holds the
session hostage and hits the harness's foreground timeout, which kills the
shell but not the run. The harness's background task is the detach: it returns
at once and re-invokes the session on exit, when the wrapper's receipt line is
the task output's last line.

with-suite-mutex is matched on an executed CLI name, so it is
dialect-independent (Bash and PowerShell alike); a `--help`/`-h` invocation is
left in the foreground. The heavy-class leg defers to `_heavy_command_class`,
imported only after the trigger-word prefilter: this guard runs on every
command call. Rewrites `run_in_background` only; the command text is untouched.
Every other input field is carried over, because `updatedInput` replaces the
tool input wholesale.
"""

from __future__ import annotations

import re
from typing import Any, Dict

from coordinator_core.bash_guards._dc_blanket_add import _awk_quote_aware_split
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

#: The CLI must be what a segment EXECUTES -- first word, or the script handed
#: to an interpreter -- never an argument (`grep -n x with-suite-mutex`).
_CLI = r"(?:\S*[/\\])?with-suite-mutex(?:\.cmd|\.ps1)?"
_MUTEX_CLI_RE = re.compile(
    r"(?:^|[;&|(]|&&|\|\|)\s*(?:&\s*)?(?:timeout\s+\S+\s+)?"
    r"(?:[\"']?\S*(?:python3?|py|bash|sh|pwsh|powershell|\$_py|\$\{?_py\}?)[\"']?\s+(?:-\S+\s+)*)?"
    r"[\"']?" + _CLI + r"[\"']?(?=$|[\s;&|)])",
)

#: Separators inside a quoted span are text, not segment boundaries.
_QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")
_SEPARATORS_RE = re.compile(r"[;&|()]")

#: A with-suite-mutex or heavy command asked only for usage runs in milliseconds.
_HELP_FLAG_RE = re.compile(r"(?:^|\s)(?:--help|-h)(?=\s|$)")
_SEGMENT_END_RE = re.compile(r"[;&|)\n]")

#: Lowercased substrings one of which every candidate command contains. A command carrying
#: none returns before `_heavy_command_class` is imported. It mirrors that module's
#: `_PREFILTER` plus the UE guard's `_PREFILTER` and `_PY_PREFILTER`; a test pins the superset.
_TRIGGERS = (
    "with-suite-mutex",
    "tsc", "typecheck", "build", "test", "jest", "mocha", "jasmine", "ava", "tox", "nox", "make",
    "pester", "cargo", "reindex", "index", "scip-rebuild", "unreal", "runuat", "project_rag",
    "watch", " -w", "recursive", " -r", "workspaces", " -ws",
    "unrealbuildtool", "build.bat", "build-plugin", "unrealeditor", "bfm_operator", "overlay",
)

_NOTE = (
    "Suite/heavy run moved to a background task; a notification with the "
    "suite-run receipt arrives when it exits."
)


def _mask_quoted_separators(cmd: str) -> str:
    return _QUOTED_RE.sub(lambda m: _SEPARATORS_RE.sub(" ", m.group(0)), cmd)


def _asks_for_help(tail: str) -> bool:
    end = _SEGMENT_END_RE.search(tail)
    return bool(_HELP_FLAG_RE.search(tail[: end.start()] if end else tail))


def _runs_suite_mutex(cmd: str) -> bool:
    """Heredoc bodies and quoted spans are data: only top-level segments are matched."""
    for seg in _awk_quote_aware_split(cmd):
        masked = _mask_quoted_separators(seg)
        for match in _MUTEX_CLI_RE.finditer(masked):
            if not _asks_for_help(masked[match.end():]):
                return True
    return False


def _is_unscoped_heavy(cmd: str, tool_input: Dict[str, Any], cwd: Any) -> bool:
    """True when the classifier gives `cmd` a heavy class and does not mark it scoped. A
    top-level segment asking for help prints and exits, so only the other segments are judged."""
    from coordinator_core.bash_guards import _heavy_command_class

    try:
        segments = _awk_quote_aware_split(cmd)
        rest = [seg for seg in segments if not _HELP_FLAG_RE.search(_mask_quoted_separators(seg))]
        if len(rest) != len(segments):
            cmd = "\n".join(rest)
        cls = _heavy_command_class.classify(cmd, tool_input, cwd if isinstance(cwd, str) else None, None)
    except Exception:
        return False
    return cls.heavy_class is not None and not cls.scoped


def check_background_suite_mutex(payload: Dict[str, Any]) -> Any:
    if payload.get("tool_name") not in COMMAND_TOOL_NAMES:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or tool_input.get("run_in_background"):
        return None
    cmd = tool_input.get("command")
    if not isinstance(cmd, str):
        return None
    low = cmd.lower()
    if not any(t in low for t in _TRIGGERS):
        return None
    if not (_runs_suite_mutex(cmd) or _is_unscoped_heavy(cmd, tool_input, payload.get("cwd"))):
        return None
    from coordinator_core.bash_guards._rewrite_support import _allow_rewrite_record

    updated = dict(tool_input)
    updated["run_in_background"] = True
    return _allow_rewrite_record(
        "background-suite-mutex", cmd, _NOTE, tool_input=updated, em_text=_NOTE
    )
