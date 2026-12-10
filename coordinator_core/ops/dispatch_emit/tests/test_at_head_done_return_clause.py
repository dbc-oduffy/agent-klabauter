"""The executor row prompt teaches the at-HEAD DONE status lines the already-delivered close reads."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.win_portability import no_console_creationflags

_PLAN = "docs/plans/p.md"
_SHA = "3d27771abc"


def _prompt() -> str:
    row = WaveRow(
        id="C1", title="t", surface="a.py", writes=["a.py"], reads=[], depends_on=[], change_kind=None,
    )
    ctx = emit.derive_plan_context("---\ntitle: P\n---\n\n# P\n\n## Goal\n\nG.\n\n## Tasks\n\nx\n", fallback_title="p")
    return emit._row_prompt(row, _PLAN, ctx)


def _spellings(prompt: str) -> tuple[str, str]:
    quoted = re.findall(r"`(DONE \([^`]*\))`", prompt)
    with_sha = [q for q in quoted if "already delivered at HEAD" in q]
    no_sha = [q for q in quoted if q == "DONE (already at HEAD)"]
    assert with_sha and no_sha, quoted
    return with_sha[0].replace("<sha>", _SHA), no_sha[0]


def _js_test(regex: str, text: str) -> bool:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = f"console.log(JSON.stringify({regex}.test({json.dumps(text)})));"
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_composed_row_prompt_carries_the_clause_after_the_measurement_clause():
    prompt = _prompt()
    assert emit._AT_HEAD_DONE_CLAUSE in prompt
    assert prompt.index(emit._OPTIONAL_MEASUREMENT_CLAUSE) < prompt.index(emit._AT_HEAD_DONE_CLAUSE)


def test_sha_spelling_matches_already_delivered_re():
    with_sha, _ = _spellings(_prompt())
    assert _js_test(ask_compose._ALREADY_DELIVERED_RE, f"C1: {with_sha}")
    assert _js_test(ask_compose._ALREADY_DELIVERED_RE, with_sha)


def test_no_sha_spelling_matches_the_delivery_note_and_reply_line_regexes():
    _, no_sha = _spellings(_prompt())
    assert _js_test(ask_compose._AT_HEAD_NO_SHA_RE, f"C1: {no_sha}")
    assert _js_test(emit._AT_HEAD_DONE_JS_RE, f"{no_sha}\nNotes: none")


def test_a_non_at_head_done_line_matches_neither_at_head_regex():
    assert not _js_test(ask_compose._AT_HEAD_NO_SHA_RE, "C1: DONE (implemented the row)")
    assert not _js_test(emit._AT_HEAD_DONE_JS_RE, "DONE (implemented the row)")
    assert not _js_test(ask_compose._ALREADY_DELIVERED_RE, "C1: DONE (already delivered at HEAD)")
