"""`_contained_child` answers on the oldest Python `pyproject.toml` allows, which has no `os.path.isjunction`."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract


@pytest.fixture
def no_junction_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.delattr(Path, "is_junction", raising=False)


def test_a_plain_child_is_contained(tmp_path: Path, no_junction_support: None) -> None:
    (tmp_path / "run").mkdir()
    assert ask_contract._contained_child(tmp_path, "run") == tmp_path.resolve() / "run"


def test_a_link_out_of_the_base_is_refused(tmp_path: Path, no_junction_support: None) -> None:
    base, outside = tmp_path / "base", tmp_path / "outside"
    base.mkdir()
    outside.mkdir()
    try:
        (base / "run").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot make symlinks")
    assert ask_contract._contained_child(base, "run") is None


def test_windows_without_junction_support_takes_the_full_resolve(no_junction_support: None, monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path("x")
    monkeypatch.setattr(ask_contract.os, "name", "nt")
    assert ask_contract._maybe_junction(path) is True
