"""A foreign red gets a halt-fix leg in the composed ask body; own reds left after the cap or a SCOPE reply still halt."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.win_portability import no_console_creationflags

from . import test_ask_compose_halt_self_correction as _base
from .test_ask_compose_halt_self_correction import _OWNED, _OWN, _OWN_TEST, _done, _green, _labels, _red

_PEER = "other/tests/test_peer.py::test_b"
_PEER_FILE = "other/tests/test_peer.py"
_PEER_SRC = "other/peer_helper.py"
_ATTR = {"node_id": _PEER, "sha": "abc1234def", "session": "sess-peer-1"}

_OLD_TAIL = "console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify, foreign: _foreignReds, wave: _reviewWave }));"
_NEW_TAIL = (
    "console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify, foreign: _foreignReds, "
    "wave: _reviewWave, self_correction: _selfCorrection, foreign_correction: _foreignCorrection }));"
)


def _drive(*, reverify, replies, arm="s") -> dict:
    """The base replay harness, also reporting `_selfCorrection` and `_foreignCorrection`."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    assert _OLD_TAIL in _base._HARNESS
    program = _base._HARNESS.replace(_OLD_TAIL, _NEW_TAIL) % {
        "sizing": json.dumps(_base._SIZING),
        "arm": json.dumps(arm),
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


def _foreign_rec(*ids) -> dict:
    return _red(*ids, foreign_red={i: [_PEER_SRC] for i in ids})


def _blocked(**extra) -> dict:
    return {"status": "BLOCKED", "paths": [], "reason": "predates the run", "needs_paths": [], **extra}


def _scope(**extra) -> dict:
    return {"status": "SCOPE", "paths": [], "reason": "direction call", "needs_paths": [], **extra}


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_red_only_dispatches_a_fix_leg_briefed_with_the_red_and_halts_nothing():
    out = _drive(
        reverify=_foreign_rec(_PEER),
        replies={
            HALT_FIX_LABEL: [_done(_PEER_FILE)],
            HALT_REVERIFY_LABEL: [{"test": _foreign_rec(_PEER), "slices": []}, {"test": _green(), "slices": []}],
        },
    )

    assert _labels(out) == [HALT_REVERIFY_LABEL, HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None
    fix = next(c for c in out["calls"] if c["label"] == HALT_FIX_LABEL)
    assert _PEER in fix["prompt"] and _PEER_SRC in fix["prompt"]
    assert out["foreign_correction"]["status"] == "fixed"
    assert not out["reverify"].get("foreign_attributed")
    assert out["self_correction"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_red_still_red_with_an_attribution_reply_is_attributed_with_its_sha_and_never_halts():
    out = _drive(reverify=_foreign_rec(_PEER), replies={HALT_FIX_LABEL: [_blocked(attribution=_ATTR)]})

    assert HALT_FIX_LABEL in _labels(out)
    assert out["halted"] is None
    assert out["reverify"]["foreign_attributed"] == [_ATTR]
    assert out["foreign_correction"]["foreign_attributed"] == [_ATTR]
    assert _PEER in out["foreign"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_red_the_fix_leg_cannot_fix_stops_progressing_and_is_attributed_without_halting():
    still = {"test": _foreign_rec(_PEER), "slices": []}
    swap = {"test": _foreign_rec(_PEER, "other/tests/test_peer.py::test_c"), "slices": []}
    out = _drive(
        reverify=_foreign_rec(_PEER),
        replies={
            HALT_FIX_LABEL: [_done(_PEER_FILE), _done(_PEER_FILE)],
            HALT_REVERIFY_LABEL: [swap, still],
        },
    )

    assert _labels(out).count(HALT_FIX_LABEL) >= 1
    assert out["halted"] is None
    assert [a["node_id"] for a in out["reverify"]["foreign_attributed"]]
    assert all(a["node_id"] for a in out["reverify"]["foreign_attributed"])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_own_red_left_after_a_fix_leg_returns_no_done_still_halts_review_blocked():
    swap = [{"test": _red(f"{_OWN_TEST}::test_{n}"), "slices": []} for n in "bc"]
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN), _done(_OWN)], HALT_REVERIFY_LABEL: swap},
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 3
    assert out["halted"]["halted"] == "review_blocked"
    assert out["halted"]["self_correction"]["status"] == "blocked"
    assert out["halted"]["self_correction"]["attempts"] == 3


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_scope_reply_on_an_own_red_still_halts_review_blocked():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_scope(needs_paths=["tools/new_cli.py"])]},
    )

    assert _labels(out) == [HALT_FIX_LABEL]
    assert out["halted"]["halted"] == "review_blocked"
    assert out["halted"]["self_correction"]["status"] == "scope"
    assert out["halted"]["self_correction"]["needs_paths"] == ["tools/new_cli.py"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_scope_reply_on_a_foreign_red_is_attributed_not_halted_and_leaves_self_correction_unchanged():
    out = _drive(reverify=_foreign_rec(_PEER), replies={HALT_FIX_LABEL: [_scope(attribution=_ATTR)]})

    assert HALT_FIX_LABEL in _labels(out)
    assert out["halted"] is None
    assert out["reverify"]["foreign_attributed"] == [_ATTR]
    assert out["foreign_correction"]["status"] == "scope"
    assert out["self_correction"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_foreign_scope_after_an_own_red_was_fixed_keeps_the_own_self_correction_record():
    out = _drive(
        reverify=_red(_OWNED, _PEER, foreign_red={_PEER: [_PEER_SRC]}),
        replies={
            HALT_FIX_LABEL: [_done(_OWN), _scope(attribution=_ATTR)],
            HALT_REVERIFY_LABEL: [{"test": _foreign_rec(_PEER), "slices": []}],
        },
    )

    assert out["halted"] is None
    assert out["self_correction"]["status"] == "fixed"
    assert out["self_correction"]["attempts"] == 1
    assert out["foreign_correction"]["status"] == "scope"
    assert out["reverify"]["foreign_attributed"] == [_ATTR]


_JS_RED = "src/app/a/route.test.ts"


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("also, reverified", [("src/app/b/route.test.ts", True), ("src/app/b/route.ts", False)])
def test_a_fix_that_reaches_a_second_js_test_file_is_reverified_and_one_that_reaches_product_code_is_not(also, reverified):
    still = {"test": _foreign_rec(_JS_RED), "slices": []}
    out = _drive(
        reverify=_foreign_rec(_JS_RED),
        replies={HALT_FIX_LABEL: [_done(_JS_RED, also)], HALT_REVERIFY_LABEL: [still, {"test": _green(), "slices": []}]},
    )

    assert _labels(out) == [HALT_REVERIFY_LABEL, HALT_FIX_LABEL] + [HALT_REVERIFY_LABEL] * reverified
    assert out["foreign_correction"]["status"] == ("fixed" if reverified else "scope")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_green_foreign_retest_leaves_the_runs_own_unmeasured_red_on_the_record():
    out = _drive(
        reverify=_red(_OWNED, _PEER, foreign_red={_PEER: [_PEER_SRC]}),
        replies={HALT_FIX_LABEL: [_scope(needs_paths=["tools/new_cli.py"])],
                 HALT_REVERIFY_LABEL: [{"test": _green(), "slices": []}]},
    )

    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"]["halted"] == "review_blocked"
    assert [f["node_id"] for f in out["halted"]["failing"]] == [_OWNED]
    assert out["halted"]["failing"][0]["message"].startswith("AssertionError in")
    assert out["foreign_correction"]["status"] == "fixed"
