"""ask_gate: an XL pm-decision sizing never halts room for the PM; the EM's pick or the engine default is recorded."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import _handler, gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo

pytestmark = pytest.mark.complete


@pytest.fixture
def repo(_bare_repo):
    (_bare_repo / ".git").mkdir()
    return _bare_repo


def _doc(repo):
    return yaml.safe_load((repo / REL).read_text(encoding="utf-8"))


@pytest.mark.parametrize("mode", ["ceo", "pm", "hands-on"])
def test_xl_pm_decision_gates_without_a_room_halt_and_records_the_default(repo, mode):
    _put(repo, tshirt="XL", route="pm-decision", mode=mode)
    halt = gate(repo, REL).halt
    assert halt is None or halt["kind"] != "room"
    doc = _doc(repo)
    assert doc["xl_exit"] == "accept_multi_session"
    assert "engine default" in doc["pm_resolution"]["xl_exit_em"]


def test_the_default_ruling_ref_is_the_run_id_when_the_gate_is_bound_to_one(repo):
    _put(repo, tshirt="XL", route="pm-decision")
    gate(repo, REL, run_id="ask-run-9")
    assert _doc(repo)["pm_resolution"]["xl_exit_em"].startswith("ask-run-9: ")


def test_a_writer_refusal_is_a_refusal_never_a_room_halt(repo, monkeypatch):
    import coordinator_core.ops.sizing_record_xl_exit as writer

    monkeypatch.setattr(writer, "_handler", lambda params, repo_root=None: {"exit_code": 1, "error": "boom"})
    _put(repo, tshirt="XL", route="pm-decision")
    halt = gate(repo, REL).halt
    assert halt["kind"] != "room" and "boom" in halt["reason"]


def test_an_em_roadmap_pick_is_recorded_instead_of_the_default(repo):
    _put(repo, tshirt="XL", route="pm-decision")
    reply = _handler(
        {
            "sizing_path": REL,
            "record": {"kind": "xl_exit", "xl_exit": "roadmap", "em_rationale": "multi-wave", "ruling_ref": "r1"},
        },
        repo,
    )
    assert reply["recorded"] == {"ok": True}
    assert reply["halt"] is None or reply["halt"]["kind"] != "room"
    doc = _doc(repo)
    assert doc["xl_exit"] == "roadmap"
    assert doc["pm_resolution"]["xl_exit_em"] == "r1: multi-wave"


def test_a_recorded_split_still_halts_split_and_shape_still_halts_room(repo):
    _put(repo, tshirt="XL", route="pm-decision", xl_exit="split")
    assert gate(repo, REL).halt["kind"] == "split"
    _put(repo, tshirt="XXL", route="shape")
    assert gate(repo, REL).halt["kind"] == "room"
