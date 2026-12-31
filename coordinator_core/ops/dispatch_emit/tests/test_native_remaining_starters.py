"""The `--fire` CLI sites, the tranche chain fire and the plan-chain runner route natively for a Claude submitter and name `no_native_path` otherwise."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge, roster
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import failed_fire_halt, tranche_chain
from coordinator_core.ops.workflow_fire import fire as fire_module
from coordinator_core.ops.workflow_fire import headless, native_route

_SCRIPT = "state/run-1.workflow.mjs"


class _OsNamed:
    """`os` with another `name`, for one module's binding; the process-global `os` is untouched."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str) -> object:
        return getattr(os, attr)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    state: dict = {"bindings": {}, "submitter": None, "sent": [], "fired": [], "headless": []}
    monkeypatch.setattr(roster, "resolve", lambda name: state["bindings"].get(name))
    monkeypatch.setattr(failed_fire_halt, "submitter_of", lambda root, run_id: state["submitter"])

    def route(msg: bridge.BridgeMessage, *, workflow_only: bool) -> bridge.Delivery:
        assert workflow_only
        state["sent"].append(msg)
        return bridge.Delivery("delivered", None, msg)

    monkeypatch.setattr(bridge, "route", route)
    monkeypatch.setattr(fire_module, "fire_workflow", lambda path, **kw: state["fired"].append((path, kw)) or {"fired": True})
    monkeypatch.setattr(headless, "start", lambda script, **kw: state["headless"].append(script) or {"started": True})
    return state


def _bind(world: dict, kind: str) -> None:
    world["submitter"] = "em-session"
    world["bindings"]["em-session"] = {"kind": kind, "id": "s1", "token": None, "argv": None}


def test_cli_fire_hands_a_claude_submitter_the_native_call_and_spawns_nothing(world: dict, tmp_path: Path) -> None:
    _bind(world, "claude")
    record = cli_module._fire_or_hand_off(_SCRIPT, cwd=str(tmp_path), run_id="run-1")
    assert record["native"] is True
    assert record["native_call"].startswith("Workflow(")
    assert world["fired"] == []
    assert len(world["sent"]) == 1
    assert native_route.minted_start_command("run-1") in world["sent"][0].content


@pytest.mark.parametrize("kind", ["codex", "agy", "grok"])
def test_cli_fire_keeps_headless_for_a_workflowless_host_and_names_it(world: dict, tmp_path: Path, kind: str, capsys) -> None:
    _bind(world, kind)
    cli_module._fire_or_hand_off(_SCRIPT, cwd=str(tmp_path), run_id="run-1")
    assert world["fired"][0][1]["run_id"] == "run-1"
    assert f"no_native_path: {kind}" in capsys.readouterr().err
    assert world["sent"] == []


def test_cli_fire_without_a_recorded_submitter_is_headless_and_unresolved(world: dict, tmp_path: Path, capsys) -> None:
    cli_module._fire_or_hand_off(_SCRIPT, cwd=str(tmp_path), run_id="run-1")
    assert len(world["fired"]) == 1
    assert "no_native_path: unresolved-host" in capsys.readouterr().err


def test_tranche_chain_default_fire_hands_off_natively_for_a_claude_submitter(world: dict, tmp_path: Path) -> None:
    _bind(world, "claude")
    emit = lambda root, request: {"path": _SCRIPT, "run_id": "run-2", "ok": True}  # noqa: E731
    outcome = tranche_chain.run_chain(tmp_path, "run-1", {}, emit=emit)
    assert outcome == {"chained": "run-2", "chain_error": None}
    assert world["headless"] == []
    assert len(world["sent"]) == 1 and "Workflow(" in world["sent"][0].content


def test_tranche_chain_default_fire_stays_headless_for_codex_and_names_it(world: dict, tmp_path: Path) -> None:
    _bind(world, "codex")
    result = tranche_chain._fire_routed(_SCRIPT, str(tmp_path), "run-2", landed_run_id="run-1")
    assert world["headless"] == [_SCRIPT]
    assert result["no_native_path"] == "codex"
    assert world["sent"] == []


def test_native_route_for_a_claude_submitter_does_not_depend_on_the_os(world: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import native_route

    _bind(world, "claude")
    monkeypatch.setattr(native_route, "os", _OsNamed("nt"))
    route = native_route.resolve("em-session")
    call = native_route.native_call(_SCRIPT, {}, "run-1")
    monkeypatch.undo()
    assert route.kind == native_route.NATIVE
    assert call.startswith("Workflow(")


def test_plan_chain_runner_stays_headless_and_prints_its_named_reason(world: dict, tmp_path: Path, monkeypatch, capsys) -> None:
    from coordinator_core.ops.plan_chain import driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(fire_module, "fire_workflow", lambda script, **kw: world["fired"].append(script) or {"log_path": ""})
    driver._default_runner(str(tmp_path))(Path("s.mjs"), session_id="sid")
    assert world["fired"] == [str(Path("s.mjs"))]
    assert "no_native_path:" in capsys.readouterr().err
