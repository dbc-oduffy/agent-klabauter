"""Reds a revise note rules sibling-owned, or the reverify classed sibling-owned, land foreign_attributed with no fix leg."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED  # noqa: F401
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from . import test_ask_compose_foreign_red_fixed as _fx
from .test_ask_compose_halt_self_correction import _OWN, _OWN_TEST, _OWNED, _done, _green, _labels, _red

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_FOOTER = [f"{_OWN_TEST}::test_codex_footer_{n}" for n in range(13)]
_RUN = "run8f29c8"


def _attributed(out) -> dict:
    return {a["node_id"]: a for a in (out["reverify"].get("foreign_attributed") or [])}


def test_thirteen_sibling_owned_reds_in_a_footprint_file_land_attributed_with_no_fix_leg_and_no_halt():
    out = _fx._drive(
        reverify=_red(*_FOOTER, sibling_owned=list(_FOOTER), ruled_foreign={n: _RUN for n in _FOOTER}),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [_fx._measured(_green())]},
    )

    assert _labels(out) == []
    assert out["halted"] is None
    got = _attributed(out)
    assert set(got) == set(_FOOTER)
    assert {a["session"] for a in got.values()} == {_RUN}


def test_an_own_red_beside_sibling_owned_reds_still_halts_review_blocked_and_names_only_the_own_red():
    out = _fx._drive(
        reverify=_red(_OWNED, *_FOOTER, sibling_owned=list(_FOOTER)),
        replies={HALT_FIX_LABEL: [_done(_OWN), _done(_OWN)], HALT_REVERIFY_LABEL: [_fx._measured(_red(_OWNED, *_FOOTER))] * 2},
    )

    assert out["halted"]["halted"] == "review_blocked"
    assert [f["node_id"] for f in out["halted"]["failing"]] == [_OWNED]
    assert set(_attributed(out)) >= set(_FOOTER)


def test_a_ruled_foreign_red_goes_straight_to_foreign_attributed_without_a_fix_leg():
    peer = _fx._PEER
    out = _fx._drive(
        reverify=_red(peer, foreign_red={peer: [_fx._PEER_SRC]}, ruled_foreign={peer: _RUN}),
        replies={HALT_REVERIFY_LABEL: [_fx._measured(_fx._foreign(peer))], HALT_FIX_LABEL: [_done(_fx._PEER_FILE)]},
    )

    assert _labels(out) == []
    assert out["halted"] is None
    fc = out["foreign_correction"]
    assert fc["attempts"] == 0 and fc["status"] == "attributed"
    assert fc["foreign_attributed"] == [{"node_id": peer, "sha": None, "session": _RUN}]
    assert _attributed(out)[peer]["session"] == _RUN


def test_an_unruled_foreign_red_still_gets_its_fix_leg_beside_a_ruled_one():
    ruled, other = _fx._PEER, "other/tests/test_peer.py::test_c"
    both = _red(ruled, other, foreign_red={ruled: [_fx._PEER_SRC], other: [_fx._PEER_SRC]}, ruled_foreign={ruled: _RUN})
    out = _fx._drive(
        reverify=both,
        replies={
            HALT_REVERIFY_LABEL: [_fx._measured(_fx._foreign(ruled, other)), _fx._measured(_green())],
            HALT_FIX_LABEL: [_done(_fx._PEER_FILE)],
        },
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 1
    fix = next(c for c in out["calls"] if c["label"] == HALT_FIX_LABEL)
    assert other in fix["prompt"] and ruled not in fix["prompt"]
    assert out["halted"] is None
    assert ruled in _attributed(out)
