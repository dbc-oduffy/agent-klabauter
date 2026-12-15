"""rag_repo_key returns the registry's canonical repos.<key> for a served root, else None."""

import json
import os
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.bash_guards import _rag_serving


def _make_repo(base: Path, name: str) -> Path:
    root = base / name
    (root / ".git").mkdir(parents=True)
    return root


def _verdict(tmp_path: Path, monkeypatch, sources, age_s: float = 0.0) -> None:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    f = state / "rag-nudge-server.json"
    f.write_text(json.dumps({"reachable": True, "sources": sources}), encoding="utf-8")
    if age_s:
        t = f.stat().st_mtime - age_s
        os.utime(f, (t, t))
    monkeypatch.setenv("COORDINATOR_RAG_STATE_DIR", str(state))
    _rag_serving._parsed.clear()


def _registry(monkeypatch, mapping, declared=()) -> None:
    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: dict(mapping))
    monkeypatch.setattr(machine_resolver, "declared_repo_keys", lambda: frozenset(declared))


def test_hyphenated_served_root_returns_registered_key(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "claude-unreal-holodeck")
    _verdict(tmp_path, monkeypatch, ["claude-unreal-holodeck"])
    _registry(monkeypatch, {"repos.claude_unreal_holodeck": str(root), "other.x": str(root)})
    assert _rag_serving.rag_repo_key(str(root)) == "repos.claude_unreal_holodeck"


def test_basename_differing_from_key_returns_registry_key(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "cockpit")
    _verdict(tmp_path, monkeypatch, ["cockpit"])
    _registry(monkeypatch, {"repos.project_opticon": str(root)})
    assert _rag_serving.rag_repo_key(str(root)) == "repos.project_opticon"


def test_alias_and_declared_key_returns_declared(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "example-game-repo")
    _verdict(tmp_path, monkeypatch, ["example-game-repo"])
    _registry(
        monkeypatch,
        {"repos.holodeck": str(root), "repos.claude_unreal_holodeck": str(root)},
        declared=["repos.claude_unreal_holodeck"],
    )
    assert _rag_serving.rag_repo_key(str(root)) == "repos.claude_unreal_holodeck"


def test_served_but_unregistered_is_none(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "lonely")
    _verdict(tmp_path, monkeypatch, ["lonely"])
    _registry(monkeypatch, {"repos.elsewhere": str(tmp_path / "elsewhere")})
    assert _rag_serving.rag_repo_key(str(root)) is None


def test_unserved_is_none_even_when_registered(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "unserved")
    _verdict(tmp_path, monkeypatch, ["something-else"])
    _registry(monkeypatch, {"repos.unserved": str(root)})
    assert _rag_serving.rag_repo_key(str(root)) is None


def test_stale_verdict_is_none(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "stale")
    _verdict(tmp_path, monkeypatch, ["stale"], age_s=_rag_serving._MAX_AGE_S + 600)
    _registry(monkeypatch, {"repos.stale": str(root)})
    assert _rag_serving.rag_repo_key(str(root)) is None


def test_registry_failure_is_none(tmp_path, monkeypatch) -> None:
    root = _make_repo(tmp_path, "boom")
    _verdict(tmp_path, monkeypatch, ["boom"])

    def _raise():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(machine_resolver, "merged_flat_registry", _raise)
    assert _rag_serving.rag_repo_key(str(root)) is None
