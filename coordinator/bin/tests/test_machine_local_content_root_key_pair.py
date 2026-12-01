"""`machine-local get` resolves only repos.content_root: a box storing only the
pre-rename key resolves nothing.

Spec backlink: docs/research/2026-10-16-unclear-claude-author-registry-key.md
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_OLD_KEY = "doe" + "_claude"


@pytest.fixture
def ml():
    spec = importlib.util.spec_from_file_location("_machine_local_under_test", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _registry(tmp_path: Path, monkeypatch, key: str) -> Path:
    target = tmp_path / "content"
    target.mkdir()
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.local.toml").write_text(
        f'[repos]\n{key} = "{target.as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.delenv("REPO_CONTENT_ROOT", raising=False)
    monkeypatch.delenv("REPO_" + _OLD_KEY.upper(), raising=False)
    return target


def test_content_root_key_resolves(ml, tmp_path, monkeypatch):
    target = _registry(tmp_path, monkeypatch, "content_root")
    rc, val = ml.resolve_one("repos.content_root")
    assert rc == ml.EXIT_OK
    assert Path(val) == target


def test_a_box_storing_only_the_old_key_resolves_nothing(ml, tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, _OLD_KEY)
    rc, _ = ml.resolve_one("repos.content_root")
    assert rc == ml.EXIT_NOT_FOUND


def test_the_old_key_still_answers_for_itself_only(ml, tmp_path, monkeypatch):
    target = _registry(tmp_path, monkeypatch, _OLD_KEY)
    rc, val = ml.resolve_one("repos." + _OLD_KEY)
    assert rc == ml.EXIT_OK
    assert Path(val) == target


def test_unrelated_repo_key_does_not_fall_back(ml, tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, _OLD_KEY)
    rc, _ = ml.resolve_one("repos.no_such_repo_xyz")
    assert rc == ml.EXIT_NOT_FOUND
