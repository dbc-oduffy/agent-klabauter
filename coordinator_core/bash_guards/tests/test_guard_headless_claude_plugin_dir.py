"""headless-claude-plugin-dir: rewrite, pass-through, and unresolvable-root deny."""

import json

import pytest

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards import guard_headless_claude_plugin_dir as g
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

ROOT = "/native/coordinator"


@pytest.fixture(autouse=True)
def _root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "_plugin_root", lambda: ROOT)
    monkeypatch.setattr(g, "_is_dev_install", lambda: True)


def _rewritten(cmd):
    out = _enveloped(g.check_headless_claude_plugin_dir)(cmd)
    assert out is not None
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "allow"
    assert "--plugin-dir" in spec["additionalContext"]
    return spec["updatedInput"]["command"]


def test_bare_print_rewritten() -> None:
    assert _rewritten('claude -p "x"') == 'claude --plugin-dir /native/coordinator -p "x"'


def test_the_hooks_module_beside_the_plugin_is_loaded_ahead_of_it(tmp_path, monkeypatch) -> None:
    for name in ("watch", "module"):
        manifest = tmp_path / "hooks-module" / name / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(g, "_plugin_root", lambda: str(tmp_path / "coordinator"))
    base = tmp_path.as_posix()
    assert _rewritten("claude -p x") == (
        f"claude --plugin-dir {base}/hooks-module/watch --plugin-dir {base}/hooks-module/module --plugin-dir {base}/coordinator -p x")


def test_exe_long_flag_rewritten() -> None:
    assert _rewritten("claude.exe --print hi") == "claude.exe --plugin-dir /native/coordinator --print hi"


def test_after_and_and_pipe_rewritten() -> None:
    assert _rewritten("cd d && claude -p x | cat") == "cd d && claude --plugin-dir /native/coordinator -p x | cat"


def test_path_and_env_prefix_rewritten() -> None:
    assert _rewritten("FOO=1 /usr/bin/claude -p x") == "FOO=1 /usr/bin/claude --plugin-dir /native/coordinator -p x"


def test_bg_rewritten() -> None:
    assert _rewritten('claude --bg -n x "go"') == 'claude --plugin-dir /native/coordinator --bg -n x "go"'


def test_agent_bg_rewritten() -> None:
    assert _rewritten("claude --agent r --bg x") == "claude --plugin-dir /native/coordinator --agent r --bg x"


def _payload(tool_name, cmd, cwd) -> str:
    return json.dumps({"tool_name": tool_name, "tool_input": {"command": cmd}, "cwd": str(cwd)})


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", ['claude --bg -n x "go"', "claude --agent r --bg x"])
def test_bg_rewritten_through_dispatch(tool_name, cmd, tmp_path: Path) -> None:
    out = dispatch.evaluate_payload_json(_payload(tool_name, cmd, tmp_path))
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "allow"
    assert "--plugin-dir /native/coordinator" in spec["updatedInput"]["command"]


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
def test_bg_with_plugin_dir_passes_through_dispatch(tool_name, tmp_path: Path) -> None:
    out = dispatch.evaluate_payload_json(_payload(tool_name, "claude --bg --plugin-dir /p x", tmp_path))
    assert "updatedInput" not in json.dumps(out)


@pytest.mark.parametrize(
    "cmd",
    [
        "claude -p x --plugin-dir /p",
        "claude --bg --plugin-dir /p x",
        'echo "claude --bg"',
        "claude --plugin-dir=/p -p x",
        "claude --bare -p x",
        "claude -p x --bare",
        "claude-author -p x",
        "claude-author.cmd -p x",
        "claude-author.ps1 --print x",
        "claude-author.py -p x",
        'echo "claude -p"',
        "grep 'claude -p' f",
        "claude --version",
        "ls",
    ],
)
def test_pass_through(cmd) -> None:
    assert _enveloped(g.check_headless_claude_plugin_dir)(cmd) is None


def test_unresolvable_root_allows_with_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "_plugin_root", lambda: None)
    out = _enveloped(g.check_headless_claude_plugin_dir)("claude -p x")
    spec = out["hookSpecificOutput"]
    assert spec.get("permissionDecision", "allow") == "allow"
    assert "updatedInput" not in spec
    assert "no coordinator skills or agents" in spec["additionalContext"]
    assert "coordinator plugin" in spec["additionalContext"].lower()


def test_no_sentinel_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "_is_dev_install", lambda: False)
    assert _enveloped(g.check_headless_claude_plugin_dir)("claude -p x") is None
    monkeypatch.setattr(g, "_plugin_root", lambda: None)
    assert _enveloped(g.check_headless_claude_plugin_dir)("claude -p x") is None


def test_is_dev_install_follows_sentinel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import coordinator_core._fleet_names as fn

    monkeypatch.undo()
    monkeypatch.setattr(fn, "_registry_paths", lambda: [str(tmp_path)])
    import coordinator_core._settings_home as sh

    monkeypatch.setattr(sh, "claude_config_dir", lambda: tmp_path / "nohome")
    assert g._is_dev_install() is False
    (tmp_path / ".coordinator-dev-repo").write_text("1")
    assert g._is_dev_install() is True
