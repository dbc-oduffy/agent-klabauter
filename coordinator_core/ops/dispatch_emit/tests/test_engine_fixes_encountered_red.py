"""A red outside the run's writes is dispatched to a HALT_FIX executor leg by the composed engine ask, never routed to an owner or an EM-performed step."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, co_tenant_owner, red_attribution
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from .test_ask_compose import _compose
from .test_ask_compose_foreign_red_fixed import _PEER, _PEER_FILE, _PEER_SRC, _drive, _foreign, _measured
from .test_ask_compose_halt_self_correction import _OWN, _OWN_TEST, _done, _green, _labels

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_OWNER_ROUTE_WORDS = ("em-performed", "route to the owner", "route to owner", "owner-route")


def _fix_opts(script: str) -> str:
    at = script.index(f"label: '{HALT_FIX_LABEL}'")
    return script[at : script.index("schema:", at)]


def test_the_default_composed_ask_dispatches_its_halt_fix_leg_on_the_executor_agent_type():
    opts = _fix_opts(_compose())

    assert "agentType: 'coordinator:executor'" in opts
    assert "model: 'sonnet'" in opts


def test_a_red_outside_the_runs_writes_is_fixed_by_a_halt_fix_leg_on_the_executor_and_the_run_continues():
    out = _drive(
        reverify=_foreign(_PEER),
        replies={
            HALT_REVERIFY_LABEL: [_measured(_foreign(_PEER)), _measured(_green())],
            HALT_FIX_LABEL: [_done(_PEER_FILE, _PEER_SRC)],
        },
    )

    assert _PEER_FILE not in (_OWN, _OWN_TEST)
    assert _labels(out).count(HALT_FIX_LABEL) == 1
    assert out["halted"] is None
    assert out["foreign_correction"]["status"] == "fixed"
    text = json.dumps(out).lower()
    for word in _OWNER_ROUTE_WORDS:
        assert word not in text


def test_a_red_outside_the_runs_writes_that_stays_unfixable_still_names_no_owner_route_or_em_step():
    out = _drive(
        reverify=_foreign(_PEER),
        replies={
            HALT_REVERIFY_LABEL: [_measured(_foreign(_PEER)), _measured(_foreign(_PEER))],
            HALT_FIX_LABEL: [_done(_PEER_FILE), _done(_PEER_FILE)],
        },
    )

    assert _labels(out).count(HALT_FIX_LABEL) >= 1
    halted_text = json.dumps(out["halted"] or {}).lower()
    for word in _OWNER_ROUTE_WORDS:
        assert word not in halted_text


def test_attribution_of_the_red_outside_the_runs_writes_is_foreign_and_never_own(tmp_path, monkeypatch):
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *a, **k: {"run_id": None})

    got = red_attribution.attribute(tmp_path, "run-1", _PEER, [_OWN, _OWN_TEST])

    assert got.kind == red_attribution.KIND_FOREIGN


def test_the_compose_module_keeps_the_halt_fix_label_it_drives():
    assert ask_compose.HALT_FIX_LABEL == HALT_FIX_LABEL
