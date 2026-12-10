"""The staged-prompt reader's own path pieces are never staged, however long the record dir is."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import compact_staging, stage_literal_runs

_LONG_DIR = "/repo/state/warp/warp-2026-12-10-" + "x" * 140 + "-20261210T174241-7573a7"


def _decl_script(sink: dict[str, str]) -> tuple[str, str]:
    stager, decl = compact_staging(sink, _LONG_DIR)
    return stager, f"{decl}\nconst a = 1;\n"


def test_residual_pass_leaves_reader_prefix_inline():
    sink: dict[str, str] = {}
    stager, script = _decl_script(sink)
    out = ask_compose._stage_residual_runs(script, stager)
    assert out == script
    assert "_readStagedPrompt(" not in out
    assert sink == {}


def test_literal_run_pass_leaves_reader_prefix_inline():
    sink: dict[str, str] = {}
    stager, script = _decl_script(sink)
    assert stage_literal_runs(script, "p", stager, floor=20) == script
    assert sink == {}


def test_ordinary_long_run_is_still_staged():
    sink: dict[str, str] = {}
    stager, _ = _decl_script(sink)
    body = "Review the diff carefully and report every finding. " * 8
    out = stage_literal_runs(repr(body), "p", stager, floor=150)
    assert "_readStagedPrompt('p-" in out
    assert len(sink) == 1
