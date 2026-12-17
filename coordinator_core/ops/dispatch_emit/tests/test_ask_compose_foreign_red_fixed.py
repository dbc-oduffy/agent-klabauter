"""A foreign red is retested, then fixed and landed by the run; a live-held test waits; no red routes to the EM."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.win_portability import no_console_creationflags

from . import test_ask_compose_halt_self_correction as _base
from .test_ask_compose import _compose
from .test_ask_compose_halt_self_correction import _OWN, _OWN_TEST, _OWNED, _done, _green, _labels, _red

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PEER = "other/tests/test_peer.py::test_b"
_PEER_FILE = "other/tests/test_peer.py"
_PEER_SRC = "other/peer_helper.py"
_HOLDER = "peer-run-1"

_OLD_TAIL = "console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify, foreign: _foreignReds, wave: _reviewWave }));"
_NEW_TAIL = (
    "console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify, foreign: _foreignReds, "
    "wave: _reviewWave, self_correction: _selfCorrection, foreign_correction: _foreignCorrection }));"
)


def _drive(*, reverify, replies) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    assert _OLD_TAIL in _base._HARNESS
    program = _base._HARNESS.replace(_OLD_TAIL, _NEW_TAIL) % {
        "sizing": json.dumps(_base._SIZING),
        "arm": json.dumps("s"),
        "own": ", ".join(json.dumps(p) for p in (_OWN, _OWN_TEST)),
        "wave": json.dumps([]),
        "reverify": json.dumps(reverify),
        "replies": json.dumps(replies),
        "refire": ask_compose._refire_next_action_helper_js(_base._SIZING),
        "recover": ask_compose._review_recover_js(
            head="H", anchor="A", session_tail="", record_dir="state/warp/r1", run_id="r1"
        ),
        "halt": ask_compose._review_blocked_halt_js(_base._SIZING),
    }
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=60, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _foreign(*ids, runs=None) -> dict:
    return _red(*ids, foreign_red={i: [_PEER_SRC] for i in ids}, **({"foreign_red_runs": {i: runs for i in ids}} if runs else {}))


def _measured(test: dict) -> dict:
    return {"test": test, "slices": []}


def test_a_sibling_runs_half_landed_red_clears_on_retest_and_spends_no_fix_leg():
    out = _drive(reverify=_foreign(_PEER), replies={HALT_REVERIFY_LABEL: [_measured(_green())], HALT_FIX_LABEL: [_done(_PEER_FILE)]})

    assert _labels(out) == [HALT_REVERIFY_LABEL]
    assert out["halted"] is None
    assert out["foreign_correction"]["status"] == "fixed"
    assert out["foreign_correction"]["retest"] == "green"
    assert out["foreign_correction"]["attempts"] == 0


def test_a_foreign_red_still_red_on_retest_is_fixed_by_a_halt_fix_leg_and_its_paths_ride_the_commit():
    out = _drive(
        reverify=_foreign(_PEER),
        replies={
            HALT_REVERIFY_LABEL: [_measured(_foreign(_PEER)), _measured(_green())],
            HALT_FIX_LABEL: [_done(_PEER_FILE, _PEER_SRC)],
        },
    )

    assert _labels(out) == [HALT_REVERIFY_LABEL, HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None
    fc = out["foreign_correction"]
    assert fc["status"] == "fixed" and fc["retest"] == "still-red"
    assert set(fc["widened"]) == {_PEER_FILE, _PEER_SRC}
    fix = next(c for c in out["calls"] if c["label"] == HALT_FIX_LABEL)
    assert "Never return BLOCKED for a red you can fix" in fix["prompt"]


def test_a_foreign_red_in_a_test_a_live_run_holds_waits_as_a_co_tenant_pause_and_is_not_fixed():
    out = _drive(
        reverify=_foreign(_PEER, runs=[_HOLDER]),
        replies={HALT_REVERIFY_LABEL: [_measured(_foreign(_PEER))], HALT_FIX_LABEL: [_done(_PEER_FILE)]},
    )

    assert _labels(out) == [HALT_REVERIFY_LABEL]
    halted = out["halted"]
    assert halted["halted"] == "co_tenant_wait"
    assert halted["refused_paths"] == [_PEER_FILE]
    assert _HOLDER in halted["reason"]
    assert CAUSE_CLEARED["co_tenant_wait"] == "co-tenant-gone"
    assert out["foreign_correction"]["status"] == "waiting"


def test_a_held_test_whose_red_clears_on_retest_never_waits():
    out = _drive(reverify=_foreign(_PEER, runs=[_HOLDER]), replies={HALT_REVERIFY_LABEL: [_measured(_green())]})

    assert _labels(out) == [HALT_REVERIFY_LABEL]
    assert out["halted"] is None


def test_an_own_red_that_stops_progressing_is_a_retest_green_pause_whose_text_names_no_em_step():
    swap = [_measured(_red(f"{_OWN_TEST}::test_{n}")) for n in "bc"]
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN), _done(_OWN)], HALT_REVERIFY_LABEL: swap},
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 3
    assert out["halted"]["halted"] == "review_blocked" and out["halted"]["blocker"] == "failing_test"
    assert CAUSE_CLEARED["review_blocked-failing_test"] == "retest-green"
    text = json.dumps(out["halted"]["next_action"]).lower()
    assert "em-performed" not in text and "route to the owner" not in text


def test_the_composed_ledger_check_runs_an_executor_leg_for_each_engine_runnable_owed_row():
    script = _compose()

    assert "owed-run" in script
    assert "'em-performed'" in script.replace('"em-performed"', "'em-performed'")
    assert re.search(r"verb:\s*'em-discharge'", script)
    owed_span = re.split(r"_owedRunIds\s*=\s*\[\]", script, maxsplit=1)[1].split("_owedNamed", 1)[0]
    assert "'operator'" not in owed_span


def test_the_composed_script_with_the_owed_run_leg_parses():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run(
        [node, "--check"], input="(async () => {\n" + _compose().replace("export const meta", "const meta") + "\n})", capture_output=True, text=True, timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr[:600]


def test_the_composed_ledger_check_names_no_em_discharge_step_for_owed_work():
    script = _compose()

    assert "em-performed: plan.tasks.mutate" not in script
    assert "Perform each, record it" not in script
    assert "Everything left is owed work no engine leg can run" in script
