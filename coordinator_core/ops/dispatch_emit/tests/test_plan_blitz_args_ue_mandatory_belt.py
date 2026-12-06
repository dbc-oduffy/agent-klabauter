"""plan_blitz_args.pre_planning binds the arg in a UE repo at M or above even with no provider."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import plan_blitz_args as pba
from coordinator_core.ops.dispatch_emit import research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.research_belt_gate_op import OP_NAME


@pytest.fixture(autouse=True)
def _no_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])


def _ue(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: value)


def test_ue_repo_at_m_with_no_declaration_binds_an_empty_provider_arg(monkeypatch, tmp_path) -> None:
    _ue(monkeypatch, True)
    got = pba.pre_planning(tmp_path, {"estimate": {"tshirt": "M"}})
    assert got == {"providers": [], "issues": [], "gate": OP_NAME, "tshirt": "M"}


def test_ue_repo_with_no_sizing_counts_the_size_as_unknown_and_binds(monkeypatch, tmp_path) -> None:
    _ue(monkeypatch, True)
    got = pba.pre_planning(tmp_path, None)
    assert got is not None and got["providers"] == [] and got["tshirt"] is None


def test_ue_repo_below_m_binds_nothing(monkeypatch, tmp_path) -> None:
    _ue(monkeypatch, True)
    assert pba.pre_planning(tmp_path, {"estimate": {"tshirt": "S"}}) is None


def test_non_ue_repo_binds_nothing(monkeypatch, tmp_path) -> None:
    _ue(monkeypatch, False)
    assert pba.pre_planning(tmp_path, {"estimate": {"tshirt": "XL"}}) is None
