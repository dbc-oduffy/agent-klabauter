"""Pins the engine-failure arm of seven query CLIs: an engine-failure exception renders the four-part message, an op's own error keeps its base line, and the exit code is the same in both branches."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]

_ENGINE_ERROR = ImportError("No module named 'coordinator_core.ops.leaf'")
_BASE_TEXT = "op-own-failure-text-7f3a"
_BASE_ERROR = RuntimeError(_BASE_TEXT)

# (script, section module collected, argv, expected exit code)
_EMIT_CLIS = [
    ("query-commit-closures", "commit_closures", [], 1),
    ("query-completion-receipts", "completion_receipts", [], 1),
    ("query-completion-rollups", "rollups", [], 1),
    ("query-routine-signals", "routine_signals", [], 1),
    ("query-goals", "goals", [], 1),
]


def _load(script: str):
    spec = importlib.util.spec_from_file_location("arm_" + script.replace("-", "_"), _BIN / (script + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub(monkeypatch, name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


def _stub_engine_chain(monkeypatch, section: str, collector) -> None:
    ctx = types.SimpleNamespace(central_state_root=Path("/nonexistent/state"))
    _stub(monkeypatch, "coordinator_core")
    _stub(monkeypatch, "coordinator_core.ops")
    emit = _stub(monkeypatch, "coordinator_core.ops.emit")
    _stub(monkeypatch, "coordinator_core.ops.emit.resolvers", resolve_context=lambda _root: ctx)
    sections = _stub(monkeypatch, "coordinator_core.ops.emit.sections")
    leaf = _stub(monkeypatch, "coordinator_core.ops.emit.sections." + section, collect=collector)
    setattr(sections, section, leaf)
    emit.sections = sections


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.syspath_prepend(str(_BIN))
    monkeypatch.syspath_prepend(str(_BIN / "lib"))


def _assert_four_parts(err: str, base_text: str) -> None:
    assert "engine route:" in err
    assert "did not run because" in err
    assert "The work did not run." in err
    assert "Update the coordinator plugin and restart the session." in err
    assert base_text not in err


def _raiser(exc):
    def _collect(*_a, **_k):
        raise exc

    return _collect


@pytest.mark.parametrize("script,section,argv,code", _EMIT_CLIS)
def test_emit_cli_engine_failure_renders_four_part_message(monkeypatch, capsys, tmp_path, script, section, argv, code):
    mod = _load(script)
    monkeypatch.setattr(mod, "resolve_repo_root_or_exit", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "resolve_agent_klabauter_root_or_exit", lambda _tool: str(tmp_path), raising=False)
    _stub_engine_chain(monkeypatch, section, _raiser(_ENGINE_ERROR))
    assert mod.main(argv) == code
    err = capsys.readouterr().err
    _assert_four_parts(err, "leaf")
    assert script in err


@pytest.mark.parametrize("script,section,argv,code", _EMIT_CLIS)
def test_emit_cli_base_error_keeps_base_line(monkeypatch, capsys, tmp_path, script, section, argv, code):
    mod = _load(script)
    monkeypatch.setattr(mod, "resolve_repo_root_or_exit", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "resolve_agent_klabauter_root_or_exit", lambda _tool: str(tmp_path), raising=False)
    _stub_engine_chain(monkeypatch, section, _raiser(_BASE_ERROR))
    assert mod.main(argv) == code
    err = capsys.readouterr().err
    assert err.strip() == "%s: %s" % (script, _BASE_TEXT)
    assert "engine route:" not in err


def _roadmap_chain(monkeypatch, exc) -> None:
    _stub(monkeypatch, "coordinator_core")
    _stub(monkeypatch, "coordinator_core.ops")
    _stub(
        monkeypatch,
        "coordinator_core.ops.emit.resolvers",
        resolve_context=lambda _root: types.SimpleNamespace(central_state_root=Path("/nonexistent/state")),
    )
    _stub(monkeypatch, "coordinator_core.ops.emit")
    _stub(monkeypatch, "coordinator_core.ops.roadmap_dag", assemble_roadmap_dag=_raiser(exc))


def test_roadmap_serve_engine_failure_renders_four_part_message(monkeypatch, capsys, tmp_path):
    mod = _load("query-roadmap-serve")
    monkeypatch.setattr(mod, "resolve_repo_root_or_exit", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "resolve_agent_klabauter_root_or_exit", lambda _tool: str(tmp_path), raising=False)
    _roadmap_chain(monkeypatch, _ENGINE_ERROR)
    assert mod.main(["--roadmap-id", "r1"]) == 1
    err = capsys.readouterr().err
    _assert_four_parts(err, "leaf")
    assert "query-roadmap-serve" in err


def test_roadmap_serve_base_error_keeps_base_line(monkeypatch, capsys, tmp_path):
    mod = _load("query-roadmap-serve")
    monkeypatch.setattr(mod, "resolve_repo_root_or_exit", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "resolve_agent_klabauter_root_or_exit", lambda _tool: str(tmp_path), raising=False)
    _roadmap_chain(monkeypatch, _BASE_ERROR)
    assert mod.main(["--roadmap-id", "r1"]) == 1
    err = capsys.readouterr().err
    assert err.strip() == "query-roadmap-serve: " + _BASE_TEXT
    assert "engine route:" not in err


def _records_stubs(monkeypatch, tmp_path, exc) -> None:
    _stub(monkeypatch, "cc_invoke", require_dispatch_engine_on_path=lambda: str(tmp_path))
    _stub(monkeypatch, "coordinator_core")
    _stub(
        monkeypatch,
        "records_query",
        _no_legacy=lambda *_a, **_k: None,
        _resolve_repo_root=lambda: str(tmp_path),
        route_mutation=_raiser(exc),
    )


def test_records_engine_failure_renders_four_part_message(monkeypatch, capsys, tmp_path):
    mod = _load("query-records")
    _records_stubs(monkeypatch, tmp_path, _ENGINE_ERROR)
    assert mod.main(["--type", "goal", "--root", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    _assert_four_parts(err, "leaf")
    assert "query-records" in err


def test_records_base_error_keeps_base_line(monkeypatch, capsys, tmp_path):
    mod = _load("query-records")
    _records_stubs(monkeypatch, tmp_path, _BASE_ERROR)
    assert mod.main(["--type", "goal", "--root", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "query-records: records.query invocation failed: " + _BASE_TEXT in err
    assert "engine route:" not in err
