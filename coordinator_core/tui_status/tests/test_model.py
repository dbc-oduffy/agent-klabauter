"""Pin the shared StatusModel render and the conformance report."""
from __future__ import annotations

import dataclasses

import pytest

from coordinator_core.tui_status import model
from coordinator_core.tui_status.model import ADAPTERS, FAMILIES, FAMILY_GLYPHS, REFERENCE, StatusModel, render


def test_field_order_is_name_context_cost_workflow_model_effort_extras():
    line = render(REFERENCE, family="claude")
    assert line.split(" · ") == [
        "unimatrix-one", "▰▰▱▱▱ 42% ctx", "~$1.50",
        "wf ask-20261203T212859-001d69 C1 -> review", "opus", "high", "repo"]


def test_glyph_set_comes_from_the_family_table():
    assert render(REFERENCE, family="codex").split(" · ")[1] == "## 42% ctx"
    assert render(REFERENCE, family="grok").split(" · ")[1] == "## 42% ctx"
    for family in ("claude", "agy", "vibe", "muse"):
        assert "▰" in render(REFERENCE, family=family)
    assert {f for f, ascii_ in FAMILY_GLYPHS.items() if ascii_} == {"codex", "grok"}
    with pytest.raises(KeyError):
        render(REFERENCE, family="nope")


def test_idle_run_renders_wf_idle_between_cost_and_model():
    line = render(dataclasses.replace(REFERENCE, run=None), family="claude")
    assert line.split(" · ")[3:] == ["wf idle", "opus", "high", "repo"]


def test_empty_optional_fields_are_dropped_and_unknown_stays_unknown():
    line = render(StatusModel(), family="agy")
    assert line == "unknown · unknown · wf idle"


def test_columns_minus_reserve_sheds_optional_fields_not_telemetry():
    wide = render(REFERENCE, family="claude", columns=200)
    assert wide == render(REFERENCE, family="claude")
    narrow = render(REFERENCE, family="claude", columns=60, reserve=0)
    held = render(REFERENCE, family="claude", columns=60, reserve=20)
    assert narrow.startswith("unimatrix-one · ▰▰▱▱▱ 42% ctx · ~$1.50")
    assert len(held) < len(narrow)
    assert held.startswith("unimatrix-one · ")
    assert render(REFERENCE, family="claude", columns=10, reserve=50) == render(REFERENCE, family="claude", columns=0)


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


def test_conformance_ignores_only_the_gauge_glyphs(monkeypatch):
    for family in FAMILIES:
        monkeypatch.setitem(ADAPTERS, family, lambda: REFERENCE)
    assert all(ok for *_, ok in model.conformance())
    monkeypatch.setitem(model.FAMILY_GLYPHS, "vibe", True)
    assert all(ok for *_, ok in model.conformance())
    monkeypatch.setattr(model, "IDLE_TOKEN", "idle")
    monkeypatch.setitem(ADAPTERS, "muse", lambda: dataclasses.replace(REFERENCE, run=None))
    assert dict((f, ok) for f, _, ok in model.conformance())["muse"] is False
