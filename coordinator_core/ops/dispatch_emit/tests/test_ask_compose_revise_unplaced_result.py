"""compose_ask_script: the run result names every accepted revise id the late leg could not place, unfiltered."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, compose_ask_script

pytestmark = pytest.mark.usefixtures("m_plus_known_arm")


@pytest.fixture(autouse=True)
def _no_runner_byte_cap(monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _compose(in_run_commit: bool) -> str:
    kw = {"in_run_commit": True, "script_path": "scratch/warp/a.workflow.mjs"} if in_run_commit else {}
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **kw, **REVIEW_KW,
    )


@pytest.mark.parametrize("in_run_commit", [True, False])
def test_terminal_result_carries_late_unplanned_unfiltered(in_run_commit):
    script = _compose(in_run_commit)
    decl = script.index("let _lateUnplanned = [];")
    ret = [m.start() for m in re.finditer(r"unplaced_revise_items: \[\.\.\._lateUnplanned\], ", script)]
    assert len(ret) == 1 and ret[0] > decl
    # one result object carries both the halted and the landed outcome
    assert script.index("halted_by: _halted", ret[0] - 400) < ret[0]
    assert "unplaced_revise_items: [..._lateUnplanned].filter" not in script
    assert "unplaced_revise_items: [..._lateUnplanned.filter" not in script
    assert "revise_rows" not in script[ret[0] : ret[0] + 80]


def test_late_leg_still_records_the_ids_the_replan_served_no_row():
    script = _compose(True)
    assert "_lateUnplanned = [...new Set([..._lateUnplanned, ..._lateRest])]" in script
    assert "_lateUnplanned = [...new Set([..._lateUnplanned, ..._ids])]" in script
