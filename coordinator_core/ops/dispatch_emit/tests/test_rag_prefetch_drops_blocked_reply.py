"""_ragBound (shared by the pipeline and ask prefetch) drops a blocked or citation-less reply and logs the drop."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import pipeline_compose as pc
from coordinator_core.ops.dispatch_emit import rag_prefetch as rp

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

_BLOCKED = "BLOCKED: no scope.md and no {scratch-dir} were provided"
_CITED = "coordinator_core/ops/dispatch_emit/pipeline_compose.py:168 the bound helper\nGaps: none."


def _bound(text: str) -> tuple[str, list[str]]:
    script = (
        f"const _RAG_MARK = {json.dumps(rp.PREFETCH_BLOCK_MARK)};\n"
        f"const _RAG_CAP = {rp.PREFETCH_BLOCK_CHAR_CAP};\n"
        "const _logs = []; const log = (m) => _logs.push(m);\n"
        f"{pc._RAG_BOUND_JS}\n"
        f"const out = _ragBound({json.dumps(text)});\n"
        "console.log(JSON.stringify({out, _logs}));\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    data = json.loads(proc.stdout)
    return data["out"], data["_logs"]


def test_blocked_reply_is_dropped_and_logged() -> None:
    out, logs = _bound(_BLOCKED)
    assert out == ""
    assert len(logs) == 1 and "dropped" in logs[0] and "BLOCKED" in logs[0]


def test_reply_without_a_citation_line_is_dropped() -> None:
    out, logs = _bound("The corpus had nothing useful to say about this work")
    assert out == "" and len(logs) == 1


def test_normal_citation_reply_passes_unchanged() -> None:
    out, logs = _bound(_CITED)
    assert out == rp.PREFETCH_BLOCK_MARK + "\n\n" + _CITED
    assert logs == []
