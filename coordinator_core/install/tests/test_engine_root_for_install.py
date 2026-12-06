"""coordinator_core/install/tests/test_engine_root_for_install.py

Spec backlink: state/dispatch-briefs/2026-08-22-warm-engine-and-door-install-from-published-root/C1.md

Asserts `resolve_engine_root_for_install()` is a pure COMPOSITION of the two
existing resolvers — never a third derivation — by pinning non-divergence
against each of them directly, not merely against its own return shape.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import engine_root as engine_root_module
from coordinator_core.install.engine_root_for_install import (
    is_scratch_engine_root,
    resolve_engine_root_for_install,
)
from coordinator_core.warm import engine_root as warm_engine_root_module


def _write_engine_stamp(root: Path) -> None:
    stamp = Path(root) / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("sha:test-fixture-stamp\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_shim_memo():
    engine_root_module._reset_shim_cache()
    yield
    engine_root_module._reset_shim_cache()


def _write_registry(ml_dir: Path, published_dir: "Path | None") -> None:
    lines = ["[repos]"]
    if published_dir is not None:
        lines.append(f'agent_klabauter = "{published_dir.as_posix()}"')
    lines.append("")
    (ml_dir / "registry.local.toml").write_text("\n".join(lines), encoding="utf-8")


def test_published_case_composes_published_engine_mirror_path(tmp_path, monkeypatch):
    settings_home = tmp_path / "settings-home"
    ml_dir = settings_home / "machine-local"
    ml_dir.mkdir(parents=True)

    published_dir = tmp_path / "published"
    (published_dir / "coordinator_core").mkdir(parents=True)
    _write_engine_stamp(published_dir)

    _write_registry(ml_dir, published_dir)

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)

    from coordinator_core.engine_root import published_engine_mirror_path

    expected = published_engine_mirror_path()
    assert expected is not None

    result = resolve_engine_root_for_install()

    assert result.kind == "published"
    assert result.root == Path(expected)
    assert result.remediation is None


def test_klabauter_front_case_composes_current_engine_clone(tmp_path, monkeypatch):
    settings_home = tmp_path / "settings-home"
    ml_dir = settings_home / "machine-local"
    ml_dir.mkdir(parents=True)
    _write_registry(ml_dir, None)

    self_root = tmp_path / "self-mirror"
    _write_engine_stamp(self_root)

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(warm_engine_root_module, "current_engine_clone", lambda: self_root)

    from coordinator_core.engine_root import published_engine_mirror_path

    assert published_engine_mirror_path() is None

    result = resolve_engine_root_for_install()

    assert result.kind == "self-rooted"
    assert result.root == warm_engine_root_module.current_engine_clone()
    assert result.root == self_root
    assert result.remediation is None


def test_agent_klabauter_dev_case_self_unstamped_falls_to_none(tmp_path, monkeypatch):
    settings_home = tmp_path / "settings-home"
    ml_dir = settings_home / "machine-local"
    ml_dir.mkdir(parents=True)
    _write_registry(ml_dir, None)

    unstamped_self = tmp_path / "unstamped-self"
    unstamped_self.mkdir()

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(
        warm_engine_root_module, "current_engine_clone", lambda: unstamped_self
    )

    from coordinator_core.engine_root import published_engine_mirror_path

    assert published_engine_mirror_path() is None
    assert not warm_engine_root_module.is_engine_root(unstamped_self)

    result = resolve_engine_root_for_install()

    assert result.kind == "none"
    assert result.root is None
    assert result.remediation is not None
    assert "machine-local set repos.agent_klabauter" in result.remediation


def test_scratch_predicate_flags_a_tree_under_a_repo_scratch_dir(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    assert is_scratch_engine_root(tmp_path / "repo" / "scratch" / "arm-x")
    assert is_scratch_engine_root(str(tmp_path / "repo" / "scratch" / "a" / "b"))


def test_scratch_predicate_accepts_a_repo_root_and_a_scratch_named_dir_outside_a_repo(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    assert not is_scratch_engine_root(tmp_path / "repo")
    assert not is_scratch_engine_root(tmp_path / "repo" / "engine")
    assert not is_scratch_engine_root(tmp_path / "loose" / "scratch" / "engine")


def test_scratch_predicate_does_not_raise_on_a_missing_path(tmp_path):
    assert is_scratch_engine_root(tmp_path / "does" / "not" / "exist") is False


def test_no_published_engine_registry_key_absent_or_unstamped(tmp_path, monkeypatch):
    settings_home = tmp_path / "settings-home"
    ml_dir = settings_home / "machine-local"
    ml_dir.mkdir(parents=True)
    _write_registry(ml_dir, None)

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)

    unstamped_self = tmp_path / "another-unstamped-self"
    unstamped_self.mkdir()
    monkeypatch.setattr(
        warm_engine_root_module, "current_engine_clone", lambda: unstamped_self
    )

    result = resolve_engine_root_for_install()

    assert result.kind == "none"
    assert result.root is None
    assert result.remediation is not None
