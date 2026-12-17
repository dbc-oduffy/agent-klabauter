"""coordinator_core.ops.dispatch_emit.wired_check — re-run a judge-cited wired check.

A judge's `command` string is untrusted input: it runs only when `census.screen` admits it as a
read-only form AND it is a single stage argv can run without a shell. Anything else demotes with
reason `not-rerunnable-at-land` and is never spawned.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from coordinator_core.roadmap import census
from coordinator_core.win_portability import no_console_creationflags

NOT_RERUNNABLE = "not-rerunnable-at-land"
READBACK_LACKS_TEXT = "readback-lacks-requirement-text"
READBACK_UNTRACKED = "readback-path-untracked"
REQUIREMENT_LINE_CHARS = 200  # mirrors ask_contract.REQUIREMENT_LINE_CHARS
_READBACK_HEADS = frozenset({"grep", "fgrep", "rg"})
_DOC_SUFFIXES = (".md", ".mdx", ".rst")
_PATTERN_FLAGS = frozenset({"-e", "--regexp"})
_VALUE_FLAGS = frozenset({"-m", "-A", "-B", "-C", "-g", "-t", "--max-count", "--glob", "--type", "--include"})
DEFAULT_TIMEOUT_S = 0.3
_OUTPUT_CAP = 2000
# Tokens a shell would act on; argv without a shell would pass them as literal arguments.
_SHELL_PUNCT = frozenset("|&;()<>")


def _demoted(reason: str, output: str = "") -> dict:
    return {"passed": False, "reason": reason, "output": output}


def _single_stage_argv(command: str) -> Optional[list[str]]:
    """The argv of `command`, or None when it is a pipeline, has a redirect or does not tokenise."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None
    if not tokens or any(set(t) <= _SHELL_PUNCT for t in tokens):
        return None
    return tokens


def _readback_parts(argv: list[str]) -> Optional[tuple[bool, list[str], list[str]]]:
    """`(fixed_string, patterns, paths)` of a grep/rg readback whose every path operand is a doc file; None otherwise."""
    if Path(argv[0]).name not in _READBACK_HEADS:
        return None
    fixed = Path(argv[0]).name == "fgrep"
    patterns: list[str] = []
    operands: list[str] = []
    skip: Optional[str] = None
    inverted = False
    for tok in argv[1:]:
        if skip is not None:
            if skip == "pattern":
                patterns.append(tok)
            skip = None
        elif tok in _PATTERN_FLAGS:
            skip = "pattern"
        elif tok in _VALUE_FLAGS:
            skip = "value"
        elif tok in ("-f", "--file") or tok.startswith("--file="):
            return None
        elif tok.startswith("-") and tok != "-":
            fixed = fixed or tok in ("--fixed-strings",) or (not tok.startswith("--") and "F" in tok[1:])
            inverted = inverted or tok == "--invert-match" or (not tok.startswith("--") and "v" in tok[1:])
        else:
            operands.append(tok)
    if not patterns and operands:
        patterns.append(operands.pop(0))
    if not patterns or not operands or any(not op.lower().endswith(_DOC_SUFFIXES) for op in operands):
        return None
    return fixed and not inverted and len(patterns) == 1, patterns, operands


def is_doc_readback(command: str) -> bool:
    """True when `command` is a single-stage grep/rg over doc files only (`.md`, `.mdx`, `.rst`): a readback."""
    argv = _single_stage_argv(str(command or ""))
    return argv is not None and _readback_parts(argv) is not None


def _normalised(text: str) -> str:
    return " ".join(text.split())


def _readback_refusal(root: Path, argv: list[str], requirement_text: str) -> Optional[str]:
    """The demotion reason for a doc readback that does not prove the row's requirement text, else None.

    The needle is the requirement's whitespace-normalised first line (`REQUIREMENT_LINE_CHARS` cap); the
    pattern must be a fixed string containing it and every path a tracked file of `root`.
    """
    parts = _readback_parts(argv)
    if parts is None:
        return None
    fixed, patterns, paths = parts
    lines = [ln for ln in requirement_text.splitlines() if ln.strip()]
    needle = _normalised(lines[0])[:REQUIREMENT_LINE_CHARS] if lines else ""
    if not fixed or not needle or not any(needle in _normalised(p) for p in patterns):
        return READBACK_LACKS_TEXT
    wanted = [p.replace("\\", "/").removeprefix("./") for p in paths]
    if any(p.startswith(("/", "../")) or ".." in p.split("/") or ":" in p for p in wanted):
        return READBACK_UNTRACKED
    if set(wanted) - set(census.tracked_targets(root, wanted)):
        return READBACK_UNTRACKED
    return None


def rerun_wired_check(
    repo_root: Path | str, command: str, timeout_s: float = DEFAULT_TIMEOUT_S, requirement_text: Optional[str] = None
) -> dict:
    """Re-run `command` at `repo_root`; return {passed, reason, output}.

    Pass is exit code 0. An inadmissible command (not read-only per `census.screen`, a pipeline or
    redirect, `python -m pytest`, an unresolvable head) returns passed False with reason
    `not-rerunnable-at-land` and is never spawned; a timeout returns passed False, reason `timeout`.

    `requirement_text` (the row's register `source_text`; None for a caller that is not row-aware) turns a
    doc readback (`is_doc_readback`) into that row's proof only when its fixed-string pattern carries the
    text's first line and every path is tracked: else it is never spawned and returns passed False with
    reason `readback-lacks-requirement-text` or `readback-path-untracked`. It narrows `census.screen`, never widens it.
    """
    root = Path(repo_root)
    command = str(command or "")
    if census.screen(command, root) is not None:
        return _demoted(NOT_RERUNNABLE)
    argv = _single_stage_argv(command)
    if argv is None or "pytest" in argv:
        return _demoted(NOT_RERUNNABLE)
    if requirement_text is not None:
        refusal = _readback_refusal(root, argv, requirement_text)
        if refusal is not None:
            return _demoted(refusal)
    head = Path(argv[0]).name
    if head in census._PY_HEADS:
        argv[0] = sys.executable
    else:
        resolved = shutil.which(argv[0])
        if resolved is None:
            return _demoted(NOT_RERUNNABLE)
        argv[0] = resolved
    try:
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True, timeout=timeout_s,
            check=False, **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return _demoted("timeout")
    except OSError as exc:
        return _demoted(NOT_RERUNNABLE, str(exc))
    output = ((proc.stdout or "") + (proc.stderr or ""))[:_OUTPUT_CAP]
    if proc.returncode == 0:
        return {"passed": True, "reason": "", "output": output}
    return {"passed": False, "reason": f"exit {proc.returncode}", "output": output}
