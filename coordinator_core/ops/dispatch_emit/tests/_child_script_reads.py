"""Shared pins for the `workflow(` calls of a launcher-child script (none) and of the launcher (starts, part reads and row reads only)."""

from __future__ import annotations

import re

STAGE_READER_CALL = "workflow({ scriptPath: reader })"

_WORKFLOW_CALL = re.compile(r"\bworkflow\(\s*\{\s*scriptPath\s*:\s*([^,}]*?)\s*(?:,\s*args\s*:\s*\{[^}]*\}\s*)?\}\s*\)")
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)
# trap: the part read spells its path `<root> + '/' + ph.path` and the row-body read `<root> + '/' + p.path`; the root's spelling varies.
_READ_TAILS = ("+'/'+ph.path", "+'/'+p.path")
_START_PATH = "scriptPath"


def assert_twin_calls_no_workflow(script: str) -> None:
    """Assert a launcher-child script (a staged twin included) holds no `workflow(` call at all.

    The twin takes its manifest parts from its start args, which the top-level launcher reads and verifies.
    """
    assert "workflow(" not in script, "a launcher-child script calls workflow(); the launcher reads for it"


def assert_only_part_and_row_reads(script: str) -> list[str]:
    """Assert the launcher ``script`` holds no stage reader and every `workflow(` is a start or a part or row read; return the whitespace-free read paths.

    Launcher script only: it starts each child by its own `scriptPath` and reads the staged twin's manifest parts and
    the plan's row-body readers for the twin, which takes the verified texts from its start args
    (`assert_twin_calls_no_workflow`); any other call is a regression. Comment lines are not calls.
    """
    code = _LINE_COMMENT.sub("", script)
    assert STAGE_READER_CALL not in code
    paths = [re.sub(r"\s+", "", arg) for arg in _WORKFLOW_CALL.findall(code)]
    assert len(paths) == code.count("workflow("), "a `workflow(` call that is not a `workflow({ scriptPath: ... })` start or read"
    reads = [p for p in paths if p != _START_PATH]
    stray = [p for p in reads if not p.endswith(_READ_TAILS)]
    assert not stray, f"`workflow(` calls that are neither a start nor a manifest part nor a plan row read: {stray}"
    return reads
