"""An id with a newline or another control character never becomes a path: `$` also matches before a final newline."""

from __future__ import annotations

import pytest

from coordinator_core import warp_live
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import path_holders, register_gate, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path, record_dir
from coordinator_core.usage import run_spend
from coordinator_core.warm import paused_runs
from coordinator_core.workflow_watch import stall

RUN = "ask-20261210T183003-59f2e5"
BAD = [RUN + "\n", RUN + "\r\n", "\n" + RUN, RUN + "\x00", RUN + "\x7f", RUN + "\t", RUN + "\u2028"]
PATTERNS = {
    "run_token": run_token._RUN_ID_RE,
    "run_token.ask": run_token._ASK_RUN_ID_RE,
    "register_gate": register_gate.RESOLUTION_RUN_ID,
    "path_holders": path_holders._RUN_ID_SHAPE,
    "run_spend": run_spend._SAFE_ID,
    "paused_runs": paused_runs._SAFE_ID_RE,
    "warp_live": warp_live._SAFE_ID_RE,
    "stall": stall._SAFE_ID_RE,
}


@pytest.mark.parametrize("bad", BAD)
def test_no_record_path_for_an_id_with_a_control_character(tmp_path, bad) -> None:
    assert not safe_id(bad)
    for build in (record_dir, measured_rev_record_path):
        with pytest.raises(ValueError):
            build(tmp_path, bad)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", sorted(PATTERNS))
def test_every_id_pattern_refuses_them_and_keeps_a_real_id(name) -> None:
    assert PATTERNS[name].match(RUN)
    assert [bad for bad in BAD if PATTERNS[name].match(bad)] == []


def test_a_real_id_still_has_its_record_dir(tmp_path) -> None:
    assert record_dir(tmp_path, RUN).name == RUN
