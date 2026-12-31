"""publish.py keys its round pin by the checkout it runs in; a chain export resolves to its source repo."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

from coordinator_core.git.repo_root import show_toplevel

if TYPE_CHECKING:
    from types import ModuleType

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_chain_export_pin_under_test", "publish.py")


def test_engine_source_root_of_a_chain_export_is_the_source_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    export = tmp_path / "export"
    export.mkdir()
    (export / ".git").write_text(f"gitdir: {source / '.git'}\n", encoding="utf-8")
    monkeypatch.setattr(publish, "_REPO_ROOT", export)
    assert publish._engine_source_root() == source


def test_engine_key_of_a_checkout_is_the_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(publish, "_REPO_ROOT", checkout)
    monkeypatch.setattr(publish, "_bootstrap_engine", lambda: None)
    monkeypatch.setattr(publish, "_resolve_show_toplevel", show_toplevel, raising=False)
    publish._engine_toplevel_key.cache_clear()
    try:
        assert Path(publish._engine_toplevel_key()) == checkout
    finally:
        publish._engine_toplevel_key.cache_clear()


def test_the_source_repo_of_a_checkout_is_the_checkout() -> None:
    assert publish._source_repo() == publish._REPO_ROOT
