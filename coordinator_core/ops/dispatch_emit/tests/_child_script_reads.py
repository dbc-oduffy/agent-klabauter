"""Shared pins for the `workflow(` calls of a launcher-child script (none for the stage) and of the launcher (only part and row reads)."""

from __future__ import annotations

import re

STAGE_READER_CALL = "workflow({ scriptPath: reader })"

_WORKFLOW_CALL = re.compile(r"\bworkflow\(\s*\{\s*scriptPath\s*:\s*([^}]*?)\s*\}\s*\)")
# trap: the part read spells its path `<root> + '/' + ph.path` and the row-body read `<root> + '/' + p.path`; the root's spelling varies.
_READ_TAILS = ("+'/'+ph.path", "+'/'+p.path")


def assert_twin_calls_no_workflow(script: str) -> None:
    """Assert a launcher-child script (a staged twin included) holds no `workflow(` call at all.

    The twin takes its manifest parts from its start args, which the top-level launcher reads and verifies.
    """
    assert "workflow(" not in script, "a launcher-child script calls workflow(); the launcher reads for it"


def assert_only_part_and_row_reads(script: str) -> list[str]:
    """Assert ``script`` holds no stage reader and every `workflow(` is a part or row read; the whitespace-free read paths.

    Shape of the launcher script and of a child script that reads its plan's row bodies; a child's stage manifest parts
    are never read here (`assert_twin_calls_no_workflow`); any other call is a regression.
    """
    assert STAGE_READER_CALL not in script
    reads = [re.sub(r"\s+", "", arg) for arg in _WORKFLOW_CALL.findall(script)]
    assert len(reads) == script.count("workflow("), "a `workflow(` call that is not a `workflow({ scriptPath: ... })` read"
    stray = [arg for arg in reads if not arg.endswith(_READ_TAILS)]
    assert not stray, f"`workflow(` reads that are neither a manifest part nor a plan row: {stray}"
    return reads
