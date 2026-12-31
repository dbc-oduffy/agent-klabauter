"""Tests for workflow_fire.native_route: positive-signal routing and the ledger-deduped handoff notice."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge, roster
from coordinator_core.ops.workflow_fire import native_route
from coordinator_core.warp_fire import NO_WORKFLOW_HOSTS


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def _bind(monkeypatch: pytest.MonkeyPatch, bindings: dict) -> None:
    monkeypatch.setattr(roster, "resolve", lambda name: bindings.get(name))


def test_registered_claude_em_resolves_native(monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, {"em": {"kind": "claude", "id": "s1", "token": None, "argv": None}})
    route = native_route.resolve("em")
    assert (route.kind, route.host) == ("native", "claude")


def test_claude_code_launcher_env_resolves_native() -> None:
    assert native_route.resolve({"CLAUDECODE": "1"}).kind == "native"


@pytest.mark.parametrize("host", sorted(NO_WORKFLOW_HOSTS))
def test_each_no_workflow_host_resolves_headless_with_its_name_by_role(
        monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _bind(monkeypatch, {"peer": {"kind": host, "id": "t", "token": None, "argv": None}})
    route = native_route.resolve("peer")
    assert (route.kind, route.host, route.reason) == ("headless", host, f"no_native_path: {host}")


@pytest.mark.parametrize("host", sorted(NO_WORKFLOW_HOSTS))
def test_each_no_workflow_host_resolves_headless_with_its_name_by_env(host: str) -> None:
    route = native_route.resolve({"COORDINATOR_AGENT_VENDOR": host, "CLAUDECODE": "1"})
    assert (route.kind, route.host, route.reason) == ("headless", host, f"no_native_path: {host}")


def test_no_positive_signal_is_headless_unresolved_not_native(monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, {})
    for principal in ("ghost", "", {}, {"CLAUDECODE": "0"}, {"COORDINATOR_AGENT_VENDOR": "unknown"}):
        route = native_route.resolve(principal)
        assert (route.kind, route.reason) == ("headless", "no_native_path: unresolved-host"), principal


def test_unreadable_roster_is_unresolved_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str):
        raise OSError("roster unreadable")

    monkeypatch.setattr(roster, "resolve", boom)
    assert native_route.resolve("em").reason == "no_native_path: unresolved-host"


def test_native_call_is_the_exact_workflow_string() -> None:
    call = native_route.native_call("a/b.js", {"k": 1}, "run-1")
    assert call == 'Workflow({"scriptPath": "a/b.js", "args": {"k": 1}})'
    with pytest.raises(ValueError):
        native_route.native_call("a/b.js", {}, "")


def test_second_handoff_notice_for_the_same_run_is_a_ledger_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[bridge.BridgeMessage] = []

    def route(msg: bridge.BridgeMessage, *, workflow_only: bool) -> bridge.Delivery:
        assert workflow_only
        sent.append(msg)
        return bridge.Delivery("delivered", None, msg)

    monkeypatch.setattr(bridge, "route", route)
    first = native_route.handoff_notice("run-1", "a/b.js", {"k": 1}, "em")
    second = native_route.handoff_notice("run-1", "a/b.js", {"k": 1}, "em")
    assert first.status == "delivered"
    assert second.status == "already-delivered"
    assert len(sent) == 1
    assert sent[0].from_identity == "workflow.fire" and sent[0].to_identity == "em"
    assert native_route.native_call("a/b.js", {"k": 1}, "run-1") in sent[0].content


def _sent_text(monkeypatch: pytest.MonkeyPatch, run_id: str, script: str) -> str:
    sent: list[bridge.BridgeMessage] = []

    def route(msg: bridge.BridgeMessage, *, workflow_only: bool) -> bridge.Delivery:
        assert workflow_only
        sent.append(msg)
        return bridge.Delivery("delivered", None, msg)

    monkeypatch.setattr(bridge, "route", route)
    native_route.handoff_notice(run_id, script, {}, "em")
    return sent[0].content


def test_notice_leads_with_the_exact_minted_run_start_command(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _sent_text(monkeypatch, "ask-1", "a/b.js")
    command = """coordinator-invoke dispatch.minted_run '{"run_id":"ask-1","action":"start"}'"""
    assert native_route.minted_start_command("ask-1") == command
    assert text.index(command) < text.index("Workflow(")


def test_notice_for_the_runs_own_script_carries_no_native_workflow_call(monkeypatch: pytest.MonkeyPatch) -> None:
    for run_id, script in (("ask-1", "state/x/ask-1.workflow.mjs"), ("ask-2", "C:\\r\\state\\ask-2.workflow.mjs")):
        text = _sent_text(monkeypatch, run_id, script)
        assert f'"run_id":"{run_id}","action":"start"' in text and "Workflow(" not in text, script


def test_undelivered_notice_is_reported_and_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses = iter(["unroutable", "delivered"])
    monkeypatch.setattr(bridge, "route", lambda msg, *, workflow_only: bridge.Delivery(next(statuses), None, msg))
    assert native_route.handoff_notice("run-2", "a/b.js", {}, "em").status == "unroutable"
    assert native_route.handoff_notice("run-2", "a/b.js", {}, "em").status == "delivered"
