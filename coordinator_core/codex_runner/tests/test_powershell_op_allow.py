"""A Claude child's op allow argv carries PowerShell rules beside the Bash rules. A grok relay names Bash."""
from __future__ import annotations

import os

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home, resolved_launcher_path

_OP = "dispatch.emit"


class _FakeOs:
    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr):
        return getattr(os, attr)


def _rules(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, flag in enumerate(argv) if flag == "--allowedTools"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


def _bash_words(rules: list[str]) -> list[str]:
    return [r[len("Bash("):-len(f" {_OP}:*)")] for r in rules if r.startswith("Bash(")]


def test_posix_argv_is_the_bash_rules_then_a_powershell_rule_per_launcher_form(home, monkeypatch):
    monkeypatch.setattr(workflow, "os", _FakeOs("posix"))
    rules = _rules(workflow._operation_allow({"op_id": _OP}))
    words = _bash_words(rules)
    quoted = workflow._settings_home_invoke()
    assert words == ["coordinator-invoke", quoted, resolved_launcher_path(), bind_settings_home(quoted)]
    assert rules == [f"Bash({w} {_OP}:*)" for w in words] + [f"PowerShell({w} {_OP}:*)" for w in words]


def test_windows_argv_adds_the_exe_and_native_launcher_forms(home, monkeypatch):
    monkeypatch.setattr(workflow, "os", _FakeOs("nt"))
    rules = _rules(workflow._operation_allow({"op_id": _OP}))
    launcher = resolved_launcher_path()
    native = launcher.replace("/", "\\")
    powershell = [r for r in rules if r.startswith("PowerShell(")]
    for word in ("coordinator-invoke", "coordinator-invoke.exe", launcher, f"{launcher}.exe", workflow._settings_home_invoke()):
        assert f"PowerShell({word} {_OP}:*)" in powershell
    for word in (native, f"{native}.exe"):
        assert f"PowerShell({word} {_OP}:*)" in powershell
    assert all(r.endswith(f" {_OP}:*)") for r in powershell)
    assert [r for r in rules if r.startswith("Bash(")] == [f"Bash({w} {_OP}:*)" for w in _bash_words(rules)]
    assert not any(r in ("PowerShell", "PowerShell(*)") for r in rules)


def test_no_op_id_still_means_no_rules(home):
    assert workflow._operation_allow({"schema": {}}) == []


def _grok_allows(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, flag in enumerate(argv) if flag == "--allow"]


@pytest.mark.parametrize("agent_type", sorted(workflow._INVOKE_ONLY_AGENT_TYPES))
def test_invoke_only_relay_allows_name_grok_bash_on_windows(home, tmp_path, monkeypatch, agent_type):
    monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok-x"])
    monkeypatch.setattr(workflow, "settings_home", lambda: home)
    monkeypatch.setattr(workflow, "os", _FakeOs("nt"))
    nt = _grok_allows(workflow._family_argv("grok", tmp_path, agent_type))
    assert nt == [workflow._RELAY_ALLOW, "Bash(coordinator-invoke.exe:*)"]
    assert "bypassPermissions" in workflow._family_argv("grok", tmp_path, agent_type)
    assert not any(rule.startswith(("PowerShell(", "Execute(")) for rule in nt)
    monkeypatch.setattr(workflow, "os", _FakeOs("posix"))
    launcher = (home / "bin" / "coordinator-invoke").as_posix()
    assert _grok_allows(workflow._family_argv("grok", tmp_path, agent_type)) == [
        f"Bash({launcher}:*)", workflow._RELAY_ALLOW]
