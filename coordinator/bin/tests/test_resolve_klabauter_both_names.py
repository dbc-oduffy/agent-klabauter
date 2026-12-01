"""Both klabauter-named resolvers return the `_resolve_agent_klabauter` ladder's `(root, class)` tuple."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_LADDER = _BIN.parent / "lib" / "resolve-agent-klabauter" / "_resolve_agent_klabauter.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _patched_ladder(monkeypatch, result):
    mod = _load(_LADDER, "_ladder_probe")
    monkeypatch.setattr(mod, "resolve_agent_klabauter_root_with_class", lambda: result)
    return mod


def test_agent_name_delegates_to_ladder(monkeypatch):
    agent = _load(_BIN / "_resolve_agent_klabauter.py", "_agent_probe")
    ladder = _patched_ladder(monkeypatch, ("/x/engine", "resolved-engine"))
    monkeypatch.setattr(agent, "_load_ladder", lambda: ladder)
    assert agent.resolve_agent_klabauter_root_with_class() == ("/x/engine", "resolved-engine")


def test_unresolved_passes_through(monkeypatch):
    agent = _load(_BIN / "_resolve_agent_klabauter.py", "_agent_probe2")
    ladder = _patched_ladder(monkeypatch, (None, "unresolved"))
    monkeypatch.setattr(agent, "_load_ladder", lambda: ladder)
    assert agent.resolve_agent_klabauter_root_with_class() == (None, "unresolved")


def test_live_path_tuple_matches_ladder_for_both_names():
    """Loaded as `_clone_bin` loads it (spec_from_file_location), both names equal the ladder's own answer."""
    expected = _load(_LADDER, "_ladder_direct").resolve_agent_klabauter_root_with_class()
    agent = _load(_BIN / "_resolve_agent_klabauter.py", "_al_resolve_klabauter")
    claude = _load(_BIN / "_resolve_claude_klabauter.py", "_al_resolve_claude")
    assert agent.resolve_agent_klabauter_root_with_class() == expected
    assert claude.resolve_claude_klabauter_root_with_class() == expected
    assert claude.resolve_agent_klabauter_root_with_class() == expected
    assert isinstance(expected, tuple) and len(expected) == 2
    assert expected[1] in {"resolved-engine", "live-working-tree", "unresolved"}


def test_shim_carries_no_ladder_copy():
    for name in ("_resolve_agent_klabauter.py", "_resolve_claude_klabauter.py"):
        text = (_BIN / name).read_text(encoding="utf-8")
        assert "COORDINATOR_ENGINE_ROOT" not in text
        assert "registry" not in text.lower()


def test_missing_ladder_raises(monkeypatch, tmp_path):
    """Refusal side: with no `_resolve_agent_klabauter.py` reachable the resolver fails loudly, not silently unresolved."""
    agent = _load(_BIN / "_resolve_agent_klabauter.py", "_agent_probe3")
    monkeypatch.setattr(agent, "_HERE", tmp_path / "a" / "b")
    with pytest.raises(FileNotFoundError):
        agent._ladder_path()
