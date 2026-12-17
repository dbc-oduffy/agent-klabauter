"""store.supersede refusal matrix and detect() honouring a later ruling that names the earlier id."""
from __future__ import annotations

import pytest

from coordinator_core.rulings import store
from coordinator_core.rulings.contract import STATUS_SUPERSEDED, Ruling
from coordinator_core.rulings.detect import detect

A_TEXT = "A pending PM ruling is not a state."
BAD = "In plan.prep_gate a pending PM ruling is a valid state."


def _r(rid, *, scope=("plan.prep_gate",), recorded="2026-11-21", text=A_TEXT, **kw):
    return Ruling(id=rid, pm_turn="state/sizings/x.yaml R1", scope=tuple(scope), text=text, recorded=recorded, **kw)


def _file(root, rid):
    return store.register_dir(root) / f"{rid}.yaml"


def _seed(root):
    assert store.append(root, _r("rule-a"))["applied"] == ["rule-a"]
    assert store.append(root, _r("rule-b", scope=("rule-a",), recorded="2026-12-01", text="Newer ruling."))["applied"] == ["rule-b"]


def test_supersede_round_trip_keeps_other_fields(tmp_path):
    _seed(tmp_path)
    out = store.supersede(tmp_path, "rule-a", "rule-b", "turn 7")
    assert out == {"applied": ["rule-a"], "refused": [], "pm_turn": "turn 7"}
    a = {r.id: r for r in store.load(tmp_path)}["rule-a"]
    assert (a.status, a.superseded_by) == (STATUS_SUPERSEDED, "rule-b")
    assert (a.text, a.scope, a.recorded, a.pm_turn) == (A_TEXT, ("plan.prep_gate",), "2026-11-21", "state/sizings/x.yaml R1")


@pytest.mark.parametrize(
    "rid,by,turn",
    [
        ("zz-absent", "rule-b", "t"),
        ("rule-a", "zz-absent", "t"),
        ("rule-a", "rule-a", "t"),
        ("rule-a", "rule-b", ""),
        ("rule-a", "rule-b", "   "),
        ("../evil", "rule-b", "t"),
    ],
)
def test_supersede_refuses_without_touching_files(tmp_path, rid, by, turn):
    _seed(tmp_path)
    before = {p.name: p.read_bytes() for p in store.register_dir(tmp_path).iterdir()}
    out = store.supersede(tmp_path, rid, by, turn)
    assert out["applied"] == [] and out["refused"][0]["id"] == rid
    assert {p.name: p.read_bytes() for p in store.register_dir(tmp_path).iterdir()} == before


def test_supersede_refuses_a_non_accepted_successor_and_a_repeat(tmp_path):
    _seed(tmp_path)
    assert store.append(tmp_path, _r("rule-old", status=STATUS_SUPERSEDED, superseded_by="rule-b"))["applied"]
    before = _file(tmp_path, "rule-a").read_bytes()
    assert store.supersede(tmp_path, "rule-a", "rule-old", "t")["refused"]
    assert _file(tmp_path, "rule-a").read_bytes() == before
    assert store.supersede(tmp_path, "rule-a", "rule-b", "t")["applied"] == ["rule-a"]
    again = _file(tmp_path, "rule-a").read_bytes()
    assert store.supersede(tmp_path, "rule-a", "rule-b", "t")["refused"]
    assert _file(tmp_path, "rule-a").read_bytes() == again


def test_supersede_refuses_a_ruling_with_no_register_file(tmp_path):
    _seed(tmp_path)
    store.upsert_verbatim(tmp_path, verbatim_id="v1", pm_turn="t", text="Verbatim.", recorded="2026-11-25")
    assert any(r.id == "v1" for r in store.load(tmp_path))
    out = store.supersede(tmp_path, "v1", "rule-b", "t")
    assert out["applied"] == [] and out["refused"][0]["id"] == "v1"
    assert not _file(tmp_path, "v1").exists()


def _flags(rulings, tmp_path):
    return detect(BAD, rulings, tmp_path).get("reasons", {})


def test_detect_flags_a_before_supersession_and_not_after(tmp_path):
    _seed(tmp_path)
    a = _r("rule-a")
    assert _flags([a], tmp_path) == {"rule-a": ["silent_override_negation"]}
    store.supersede(tmp_path, "rule-a", "rule-b", "t")
    assert "rule-a" not in _flags(store.load(tmp_path), tmp_path)


def test_a_later_ruling_naming_a_in_scope_clears_the_flag(tmp_path):
    a, b = _r("rule-a"), _r("rule-b", scope=("rule-a",), recorded="2026-11-21", text="Newer.")
    assert detect(BAD, [a, b], tmp_path)["verdict"] == "pass"
    assert detect(BAD, iter([a, b]), tmp_path)["verdict"] == "pass"


@pytest.mark.parametrize(
    "b_kw",
    [
        {"recorded": "2026-11-01"},
        {"recorded": ""},
    ],
)
def test_an_earlier_or_undated_naming_ruling_does_not_clear(tmp_path, b_kw):
    a = _r("rule-a")
    b = _r("rule-b", scope=("rule-a",), text="Other.", **b_kw)
    assert _flags([a, b], tmp_path) == {"rule-a": ["silent_override_negation"]}


def test_an_absent_naming_ruling_and_a_mutual_pair_keep_the_flag(tmp_path):
    a = _r("rule-a")
    assert _flags([a], tmp_path) == {"rule-a": ["silent_override_negation"]}
    a2 = _r("rule-a", scope=("plan.prep_gate", "rule-b"))
    b2 = _r("rule-b", scope=("rule-a",), text="Other.")
    assert "rule-a" in _flags([a2, b2], tmp_path)


def test_a_glob_scope_token_never_supersedes(tmp_path):
    a = _r("rule-a")
    b = _r("rule-b", scope=("rule-*", "*"), text="Other.", recorded="2026-12-01")
    assert _flags([a, b], tmp_path) == {"rule-a": ["silent_override_negation"]}
