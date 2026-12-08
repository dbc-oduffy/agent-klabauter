"""Rung order, in-process last rung and typed refusal of resolve_coordinator_root."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import content_root_resolve
from coordinator_core.ops.emit import resolvers


def _root(base: Path, name: str) -> Path:
    root = base / name
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "query-records.py").write_text("")
    return root


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """All rungs empty: env unset, co-located absent, registry empty, in-process unresolved."""
    monkeypatch.delenv("COORDINATOR_ROOT", raising=False)
    fake_module = tmp_path / "a" / "b" / "c" / "d" / "resolvers.py"
    monkeypatch.setattr(resolvers, "__file__", str(fake_module))
    monkeypatch.setattr(resolvers, "_registry_coordinator_root", lambda: None)
    monkeypatch.setattr(
        content_root_resolve, "resolve_plugin_content_root", lambda: (None, "unresolved")
    )

    def _no_spawn(*a, **k):
        raise AssertionError("resolve_coordinator_root must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", _no_spawn)
    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    return tmp_path


def test_env_wins_over_every_other_rung(isolated, monkeypatch):
    env_root = _root(isolated, "env")
    monkeypatch.setenv("COORDINATOR_ROOT", str(env_root))
    monkeypatch.setattr(resolvers, "_registry_coordinator_root", lambda: _root(isolated, "reg"))
    monkeypatch.setattr(
        content_root_resolve,
        "resolve_plugin_content_root",
        lambda: (str(_root(isolated, "last")), "content-ladder"),
    )
    assert resolvers.resolve_coordinator_root() == env_root


def test_colocated_beats_registry_and_last_rung(isolated, monkeypatch):
    colocated = _root(isolated / "a", "coordinator")
    monkeypatch.setattr(resolvers, "_registry_coordinator_root", lambda: _root(isolated, "reg"))
    monkeypatch.setattr(
        content_root_resolve,
        "resolve_plugin_content_root",
        lambda: (str(_root(isolated, "last")), "content-ladder"),
    )
    assert resolvers.resolve_coordinator_root() == colocated


def test_registry_beats_last_rung(isolated, monkeypatch):
    reg = _root(isolated, "reg")
    monkeypatch.setattr(resolvers, "_registry_coordinator_root", lambda: reg)
    monkeypatch.setattr(
        content_root_resolve,
        "resolve_plugin_content_root",
        lambda: (str(_root(isolated, "last")), "content-ladder"),
    )
    assert resolvers.resolve_coordinator_root() == reg


def test_last_rung_resolves_in_process_with_zero_spawns(isolated, monkeypatch):
    last = _root(isolated, "last")
    monkeypatch.setattr(
        content_root_resolve,
        "resolve_plugin_content_root",
        lambda: (str(last), "content-ladder"),
    )
    assert resolvers.resolve_coordinator_root() == last


def test_last_rung_without_query_records_is_refused(isolated, monkeypatch):
    stale = isolated / "stale"
    stale.mkdir()
    monkeypatch.setattr(
        content_root_resolve,
        "resolve_plugin_content_root",
        lambda: (str(stale), "clone-root"),
    )
    with pytest.raises(resolvers.CoordinatorRootUnresolved) as exc:
        resolvers.resolve_coordinator_root()
    assert "stale/partial" in str(exc.value)


def test_no_code_path_references_claude_bin():
    import inspect

    src = inspect.getsource(resolvers.resolve_coordinator_root) + inspect.getsource(
        resolvers._registry_coordinator_root
    )
    assert ".claude/bin" not in src
    assert "import subprocess" not in src


def test_all_rungs_fail_names_every_rung(isolated, monkeypatch):
    monkeypatch.setenv("COORDINATOR_ROOT", str(isolated / "nope"))
    with pytest.warns(UserWarning):
        with pytest.raises(resolvers.CoordinatorRootUnresolved) as exc:
            resolvers.resolve_coordinator_root()
    assert isinstance(exc.value, RuntimeError)
    msg = str(exc.value)
    for rung in ("COORDINATOR_ROOT env", "co-located", "machine-local registry", "resolve_plugin_content_root"):
        assert rung in msg
    assert str(isolated / "nope") in msg
