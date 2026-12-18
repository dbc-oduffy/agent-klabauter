"""check-dispatch-event-parity: plugin-root resolution, production-only legs, equal and diverging verdicts."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dispatch_event_parity"


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location("check_dispatch_event_parity_under_test", _BIN / "check-dispatch-event-parity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plugin(tmp_path):
    root = tmp_path / "plugin"
    (root / "hooks").mkdir(parents=True)
    manifest = {
        "PreToolUse": [
            {"matcher": "Agent|Workflow", "door_op": "hooks.guard_brief_prescribed_method"},
            {"matcher": "Workflow", "script": "em-presubmit-advisory.py"},
            {"matcher": "Workflow", "script": "preuse-workflow-dispatch.py"},
            {"matcher": "Write|Edit", "door_op": "hooks.preuse_write_dispatch", "then_script": "preuse-write-dispatch.py"},
            {"matcher": "Write", "script": "guard-home-root-write.py"},
            {"matcher": "Bash", "script": "guard-self-clone-into-repo.py"},
        ]
    }
    (root / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.fixture
def settings(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "hook-run").write_text("", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _stub_runs(monkeypatch, mod, production_out, native_out, seen=None):
    def fake_run(argv, **kwargs):
        if seen is not None:
            seen.append((argv, kwargs))
        out = native_out if "--stdin-hook" in argv else production_out
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)


def test_refuses_naming_the_key_when_no_plugin_root_resolves(mod, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_bash.json")])
    assert rc == 2
    assert "refused: CLAUDE_PLUGIN_ROOT unset" in capsys.readouterr().out


def test_resolves_plugin_root_from_installed_plugins_when_env_unset(mod, monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    claude = tmp_path / "claude"
    (claude / "plugins").mkdir(parents=True)
    installed = {"version": 2, "plugins": {
        "other@m": [{"installPath": "/not/this"}],
        "coordinator@mkt": [{"scope": "user", "installPath": str(tmp_path / "coord")}],
    }}
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(installed), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    assert mod.resolve_plugin_root() == tmp_path / "coord"


def test_env_plugin_root_outranks_installed_plugins(mod, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "from-env"))
    assert mod.resolve_plugin_root() == tmp_path / "from-env"


def test_production_only_legs_come_from_the_manifest(mod, plugin):
    assert mod.production_only_legs(plugin, "PreToolUse", "Workflow") == [
        "em-presubmit-advisory.py", "block-unharvested-canvas-dispatch.py"]
    assert mod.production_only_legs(plugin, "PreToolUse", "Write") == ["guard-home-root-write.py"]
    assert mod.production_only_legs(plugin, "PreToolUse", "Bash") == ["guard-self-clone-into-repo.py"]


def test_equal_envelopes_print_parity_equal_and_exit_zero(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    seen = []
    _stub_runs(monkeypatch, mod, "", "{}\n", seen)
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    out = capsys.readouterr().out
    assert rc == 0
    assert "parity: equal" in out
    legs_line = next(line for line in out.splitlines() if line.startswith("PRODUCTION_ONLY_LEGS:"))
    ledger = mod.load_ledger()
    assert f"em-presubmit-advisory.py ({ledger['em-presubmit-advisory'].reason})" in legs_line
    assert f"block-unharvested-canvas-dispatch.py ({ledger['block-unharvested-canvas-dispatch'].reason})" in legs_line
    prod_argv, prod_kwargs = seen[0]
    assert prod_argv[1:] == [str(plugin / "hooks" / "scripts" / "hook-dispatch.py"), "PreToolUse"]
    cwd = json.loads(prod_kwargs["input"])["cwd"]
    assert cwd == prod_kwargs["cwd"] == seen[1][1]["cwd"]
    assert not Path(cwd).exists()


def test_diverging_envelopes_print_a_diff_and_exit_one(mod, monkeypatch, plugin, settings, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}
    _stub_runs(monkeypatch, mod, json.dumps(deny), "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_write.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "parity: equal" not in out
    assert '+    "permissionDecision": "deny"' not in out
    assert '-    "permissionDecision": "deny"' in out


def test_native_op_legs_are_not_listed_as_production_only(mod, plugin):
    ledger = mod.load_ledger()
    assert mod.production_only_legs(plugin, "PreToolUse", "Write", ledger) == []
    assert mod.production_only_legs(plugin, "PreToolUse", "Bash", ledger) == []
    assert mod.production_only_legs(plugin, "PreToolUse", "Workflow", ledger) == [
        "em-presubmit-advisory.py", "block-unharvested-canvas-dispatch.py"]


def test_a_production_only_leg_without_a_ledger_reason_exits_one(mod, monkeypatch, plugin, settings, capsys):
    manifest = json.loads((plugin / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    manifest["PreToolUse"].append({"matcher": "Workflow", "script": "guard-not-in-the-ledger.py"})
    (plugin / "hooks" / "dispatch-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    _stub_runs(monkeypatch, mod, "", "")
    rc = mod.main(["--event", "PreToolUse", "--fixture", str(_FIXTURES / "pretooluse_workflow.json")])
    out = capsys.readouterr().out
    assert rc == 1
    assert "no ledger reason for production-only leg(s): guard-not-in-the-ledger.py" in out
    assert "parity: equal" not in out


#: Blocking PreToolUse EventRow matcher -> the deny fixtures production denies from a non-git cwd.
_DENY_FIXTURES = {
    "Bash|PowerShell": ("deny_bash_find_root.json", "deny_bash_recursive_grep.json", "deny_bash_home_root_write.json"),
    "Read|Grep|Glob": ("deny_grep_drive_root.json",),
    "Workflow": ("deny_workflow_engine_ask_no_repo.json",),
    "Write|Edit|MultiEdit|NotebookEdit": ("deny_write_home_root.json",),
}
#: Blocking rows with no deny payload from a non-git cwd, each with the probed reason.
_NO_FOREIGN_CWD_DENY = {
    "Agent|Workflow": "guard_brief_prescribed_method judges a brief against the repo's .claude/route-table.json; a non-git cwd has none",
    "Agent": "at the default guard level an unenumerated agent type answers an advisory, never a deny, and a suite-command brief answers nothing",
    "SendMessage": "preuse_sendmessage_dispatch is advisory only and never denies",
}


def _blocking_pretooluse_matchers():
    from coordinator_core.hooks import event_dispatch

    return {row.matcher for row in event_dispatch.EVENT_TABLE if row.event == "PreToolUse" and not row.advisory}


def test_every_blocking_pretooluse_row_has_a_deny_fixture_or_a_named_reason():
    rows = _blocking_pretooluse_matchers()
    assert rows == set(_DENY_FIXTURES) | set(_NO_FOREIGN_CWD_DENY)
    assert not set(_DENY_FIXTURES) & set(_NO_FOREIGN_CWD_DENY)
    assert all(_NO_FOREIGN_CWD_DENY.values())


def test_deny_fixtures_exist_and_their_tool_matches_their_row():
    import re

    shipped = {path.name for path in _FIXTURES.glob("deny_*.json")}
    assert shipped == {name for names in _DENY_FIXTURES.values() for name in names}
    for matcher, names in _DENY_FIXTURES.items():
        for name in names:
            payload = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
            assert payload["hook_event_name"] == "PreToolUse"
            assert re.fullmatch(matcher, payload["tool_name"]), name


def test_deny_fixtures_name_no_machine_path():
    for path in _FIXTURES.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text and "C:\\" not in text and "/home/" not in text, path.name


def test_shipped_fixtures_are_pretooluse_payloads_for_each_family():
    names = {"pretooluse_workflow.json": "Workflow", "pretooluse_bash.json": "Bash", "pretooluse_write.json": "Write"}
    for name, tool in names.items():
        payload = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
        assert payload["hook_event_name"] == "PreToolUse"
        assert payload["tool_name"] == tool
