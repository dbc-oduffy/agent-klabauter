"""Pin the shared StatusModel render and the conformance report."""
from __future__ import annotations

import dataclasses

import pytest

from coordinator_core.tui_status import model
from coordinator_core.tui_status.model import ADAPTERS, FAMILIES, REFERENCE, StatusModel, render


def test_field_order_is_name_model_effort_context_cost_workflow_extras():
    line = render(REFERENCE, family="claude")
    assert line.split(" · ") == [
        "unimatrix-one", "opus", "high", "▰▰▱▱▱ 42% ctx", "~$1.50",
        "wf ask-20261203T212859-001d69 C1 -> review", "repo"]


def test_every_family_renders_the_same_line_and_an_unknown_family_is_refused():
    wide = render(REFERENCE, family="claude")
    assert all(render(REFERENCE, family=family) == wide for family in FAMILIES)
    with pytest.raises(KeyError):
        render(REFERENCE, family="nope")


def test_idle_run_renders_wf_idle_after_cost_and_before_extras():
    line = render(dataclasses.replace(REFERENCE, run=None), family="claude")
    assert line.split(" · ")[1:] == ["opus", "high", "▰▰▱▱▱ 42% ctx", "~$1.50", "wf idle", "repo"]


def test_empty_optional_fields_are_dropped_and_unknown_stays_unknown():
    line = render(StatusModel(), family="agy")
    assert line == "unknown · unknown · wf idle"


def test_cost_note_renders_after_the_cost_for_every_family():
    status = dataclasses.replace(REFERENCE, partial=True, cost_note="(no price: opus-9)")
    for family in FAMILIES:
        assert "~$1.50 (no price: opus-9)" in render(status, family=family).split(" · ")


def test_partial_cost_carries_no_mark_for_every_family():
    status = dataclasses.replace(REFERENCE, usd=2.55, partial=True)
    assert len(FAMILIES) == 6
    for family in FAMILIES:
        assert "~$2.55" in render(status, family=family).split(" · ")


def test_effort_suffix_on_the_model_is_stripped_and_fills_a_missing_effort():
    line = render(StatusModel(model="Gemini 4 Carbon (Medium)", effort="medium"), family="agy")
    assert line == "Gemini 4 Carbon · medium · unknown · unknown · wf idle"
    derived = StatusModel(model="Gemini 4 Carbon (High)")
    assert (derived.model, derived.effort) == ("Gemini 4 Carbon", "high")
    assert StatusModel(model="gpt-5", effort={"level": "low"}).effort == "low"


def test_columns_minus_reserve_sheds_optional_fields_not_telemetry():
    wide = render(REFERENCE, family="claude", columns=200)
    assert wide == render(REFERENCE, family="claude")
    narrow = render(REFERENCE, family="claude", columns=60, reserve=0)
    held = render(REFERENCE, family="claude", columns=60, reserve=20)
    assert narrow == "unimatrix-one · ▰▰▱▱▱ 42% ctx · ~$1.50 · wf ask-001d69 C1"
    assert len(held) < len(narrow)
    assert held.startswith("unimatrix-one · ")
    assert render(REFERENCE, family="claude", columns=10, reserve=50) == render(REFERENCE, family="claude", columns=0)


def test_width_sheds_extras_then_the_long_run_id_then_effort_then_model():
    sheds = [render(REFERENCE, family="claude", columns=c) for c in (200, 80, 60, 50, 38)]
    assert sheds[0].endswith("-> review · repo")
    assert sheds[1] == "unimatrix-one · opus · high · ▰▰▱▱▱ 42% ctx · ~$1.50 · wf ask-001d69 C1 · repo"
    assert sheds[2] == "unimatrix-one · ▰▰▱▱▱ 42% ctx · ~$1.50 · wf ask-001d69 C1"
    assert sheds[3] == "unimatrix-one · opus · ▰▰▱▱▱ 42% ctx · ~$1.50"
    assert sheds[4] == "unimatrix-one · ▰▰▱▱▱ 42% ctx · ~$1.50"


def test_styled_gauge_is_painted_at_its_slot_after_the_model_and_effort(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    hot = dataclasses.replace(REFERENCE, context_pct=80)
    parts = render(hot, family="claude", styled=True).split(model.SEPARATOR)
    assert parts[:3] == ["unimatrix-one", "opus", "high"]
    assert parts[3] == f"{model.ORANGE}▰▰▰▰▱ 80% ctx{model.RESET}"
    assert parts[4] == "~$1.50"
    bare = dataclasses.replace(REFERENCE, model=None, effort=None, context_pct=80)
    assert render(bare, family="claude", styled=True).split(model.SEPARATOR)[1] == f"{model.ORANGE}▰▰▰▰▱ 80% ctx{model.RESET}"


def test_model_is_frozen_and_rejects_an_unknown_basis():
    with pytest.raises(dataclasses.FrozenInstanceError):
        REFERENCE.name = "x"  # type: ignore[misc]
    with pytest.raises(ValueError):
        StatusModel(context_basis="bogus")


def test_window_basis_renders_win():
    assert "42% win" in render(dataclasses.replace(REFERENCE, context_basis="window"), family="claude")


def test_adapters_cover_every_family_and_an_unconverted_one_does_not_raise_from_conformance(monkeypatch):
    assert set(ADAPTERS) == set(FAMILIES)
    monkeypatch.setitem(ADAPTERS, "agy", lambda: REFERENCE)
    monkeypatch.setitem(ADAPTERS, "grok", lambda: dataclasses.replace(REFERENCE, usd=9))
    monkeypatch.setitem(ADAPTERS, "codex", lambda: REFERENCE)
    rows = {family: ok for family, _, ok in model.conformance()}
    assert rows["agy"] is True and rows["codex"] is True
    assert rows["grok"] is False


def test_conformance_holds_a_family_to_the_reference_line_in_the_canonical_order(monkeypatch):
    for family in FAMILIES:
        monkeypatch.setitem(ADAPTERS, family, lambda: REFERENCE)
    rows = {family: (line, ok) for family, line, ok in model.conformance()}
    for family in ("claude", "codex", "agy"):
        assert rows[family] == (render(REFERENCE, family="claude", styled=True), True)
    monkeypatch.setattr(model, "IDLE_TOKEN", "idle")
    monkeypatch.setitem(ADAPTERS, "muse", lambda: dataclasses.replace(REFERENCE, run=None))
    assert dict((f, ok) for f, _, ok in model.conformance())["muse"] is False
