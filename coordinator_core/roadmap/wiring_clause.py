"""coordinator_core.roadmap.wiring_clause — refuse an exit-criterion statement that names no
wiring path or no runnable check.

"Done" needs a way in (an entry point someone can invoke) and a way to see it work (a check that
runs). Pure in-process regex; no spawns, no I/O, so a named path is not verified to be tracked.
"""

from __future__ import annotations

import re
from typing import Optional

from coordinator_core.roadmap.post_stamp_clause import (
    EXIT_CRITERION_REFUSAL_HEAD,
    REMEDIATION_MARKER,
)

_INVOKE = re.compile(r"\bcoordinator-invoke\s+[a-z][\w.\-]*", re.IGNORECASE)
# A dotted op name (`sizing.accept_exit_criterion`); a file name such as `plan.md` is not one.
_FILE_EXTS = frozenset({
    "py", "md", "json", "yaml", "yml", "sh", "txt", "toml", "ts", "js", "cfg", "ini", "csv", "log",
    "lock", "html", "rs", "cpp", "h",
})
_DOTTED_OP = re.compile(r"(?<![\w./\-])([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)(?![\w/\-])")
# A CLI script under a bin/ or scripts/ directory.
_CLI_PATH = re.compile(r"(?<![\w.\-])(?:[\w.\-]+/)*(?:bin|scripts)/[\w.\-]+\.(?:py|sh)\b")
_NATIVE_CLI_PATH = re.compile(r"`(?:[A-Z]:)?(?:[\\/])?(?:[\w. -]+[\\/])+[\w. -]+\.exe`", re.IGNORECASE)
# external-constraint: consumer_clause's remediation wording sends authors to write "a backticked
# consumer command" (`fitter report --json`), so one that reads like an invocation — a word, then
# what it is invoked with — is a wiring entry point. A check invocation (pytest, or one of
# _SCRIPT_RUN's interpreters) names a way to see the work, not a way in, so it is not one.
_CHECK_HEADS = r"(?:python3?|py|pytest|node|pwsh|powershell|bash|sh)\b"
_BACKTICKED_COMMAND = re.compile(r"`(?!" + _CHECK_HEADS + r")[A-Za-z_][\w\-]*(?:\s+[^\s`/\\]+)+`")
# An interpreter running a script at any repo path (`python Tools/verify_prebuild.py`) is both.
_SCRIPT_RUN = re.compile(
    r"\b(?:python3?|py|node|tsx|ts-node|bun|deno|pwsh|powershell|bash|sh)(?:\s+-[\w\-]+)*\s+[\w.\-/\\]+\.(?:py|mjs|js|ts|ps1|sh)\b",
    re.IGNORECASE,
)

_MCP_NAME = re.compile(
    r"`([A-Za-z_][\w\-]*)`\s+MCP\s+tool\b|\bMCP\s+tool\s+`([A-Za-z_][\w\-]*)`|\b(mcp__[A-Za-z0-9\-]+__[A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)

_BACKTICKED = re.compile(r"`([^`]+)`")
_PYTEST = re.compile(r"\b(?:python3?\s+-m\s+)?pytest\b|\bpython3?\s+-m\s+pytest\b", re.IGNORECASE)
_TEST_PATH = re.compile(r"(?<![\w.\-])(?:[\w.\-]+/)*(?:tests?/[\w.\-/]*|test_[\w.\-]+\.py)")

# A backticked span still holding a `<placeholder>` is the template, not a wiring name.
_PLACEHOLDER_SPAN = re.compile(r"`[^`]*<[^<>`]+>[^`]*`")

_TEMPLATE = (
    "name the entry point and the check, e.g. "
    "'`coordinator-invoke <op>` <does X>; `python -m pytest <test file>` passes'"
)


def _entry_point(text: str) -> bool:
    if _NATIVE_CLI_PATH.search(text):
        return True
    if _INVOKE.search(text) or _CLI_PATH.search(text) or _SCRIPT_RUN.search(text) or _MCP_NAME.search(text):
        return True
    if _BACKTICKED_COMMAND.search(text):
        return True
    return any(m.group(1).rsplit(".", 1)[-1] not in _FILE_EXTS for m in _DOTTED_OP.finditer(text))


def named_wiring(text: str) -> tuple[list[str], list[str]]:
    """Entry-point clauses and pytest-check clauses for the names found in `text`; empty lists when it names none."""
    text = " ".join(str(text or "").split())
    entries = [f"{m.group(0)} is the entry point" for m in _CLI_PATH.finditer(text)]
    entries.extend(f"{m.group(0)} is the entry point" for m in _NATIVE_CLI_PATH.finditer(text))
    for m in _BACKTICKED_COMMAND.finditer(text):
        entry = f"{m.group(0)} is the entry point"
        if entry not in entries:
            entries.append(entry)
    for m in _DOTTED_OP.finditer(text):
        if m.group(1).rsplit(".", 1)[-1] not in _FILE_EXTS:
            entries.append(f"`coordinator-invoke {m.group(1)}` is the entry point")
    for m in _MCP_NAME.finditer(text):
        name = m.group(1) or m.group(2) or m.group(3)
        entries.append(f"`{name}` MCP tool is the entry point")
    checks = [f"`python -m pytest {m.group(0)}` passes" for m in _TEST_PATH.finditer(text) if m.group(0).endswith(".py")]
    return entries, checks


def _runnable_check(text: str) -> bool:
    text = _NATIVE_CLI_PATH.sub("", text)
    if _PYTEST.search(text) or _TEST_PATH.search(text) or _SCRIPT_RUN.search(text):
        return True
    return any(len(m.group(1).split()) > 1 for m in _BACKTICKED.finditer(text))


def wiring_clause_refusal(statement: object) -> Optional[str]:
    """Refusal message when `statement` lacks a wiring path or a runnable check, else None.

    Entry point: `coordinator-invoke <op>`, a dotted op name, a `bin/`/`scripts/` CLI path, a named
    MCP tool, or a backticked consumer command (`fitter report --json`); a check invocation
    (pytest, an interpreter run) names a check, not an entry point.
    Check: a backticked multi-word command, or a pytest invocation or test path; the bare phrase "tests ... pass" names no command.
    The refusal shares `EXIT_CRITERION_REFUSAL_HEAD` / `REMEDIATION_MARKER` with the other
    exit-criterion refusals so remediable-wording consumers keep parsing it.
    """
    text = " ".join(str(statement or "").split())
    text = _PLACEHOLDER_SPAN.sub("", text)
    missing = []
    if not _entry_point(text):
        missing.append("wiring path (`coordinator-invoke <op>`, an op name, a CLI path or a backticked command)")
    if not _runnable_check(text):
        missing.append("runnable check (a backticked command or a pytest path)")
    if not missing:
        return None
    return (
        f"{EXIT_CRITERION_REFUSAL_HEAD}claim with no {' and no '.join(missing)}; "
        f"{REMEDIATION_MARKER}{_TEMPLATE}."
    )
