"""Tests for hooks.holodeck_research_first_nag: the plugin's nag, served from payload env only."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import ue_research_first as nag

KEY = "holodeck-control@claude-unreal-holodeck"
NAG_TEXT = "RESEARCH FIRST (stub)"
LIB_SRC = (
    f"NAG_TEXT = {NAG_TEXT!r}\n"
    "def is_ue_project(root):\n"
    "    import os\n"
    "    return os.path.isfile(os.path.join(root, 'game.uproject'))\n"
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    nag._cache.clear()
    yield
    nag._cache.clear()


def _plugin(home: Path, *, lib_src: str = LIB_SRC, enabled: bool = True, via: str = "marketplace") -> Path:
    market = home / "plugins" / "claude-unreal-holodeck"
    root = market / "holodeck-control"
    scripts = root / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "holodeck-control"}), encoding="utf-8")
    (scripts / "ue_research_first_lib.py").write_text(lib_src, encoding="utf-8")
    install = root if via == "marketplace" else home / "plugins" / "cache" / "gone" / "holodeck-control" / "1.1.0"
    if via == "marketplace":
        (market / ".claude-plugin").mkdir()
        (market / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "holodeck-control", "source": "./example-game-repo-control"}]}), encoding="utf-8"
        )
    (home / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {KEY: [{"scope": "user", "installPath": str(install)}]}}),
        encoding="utf-8",
    )
    (home / "settings.json").write_text(json.dumps({"enabledPlugins": {KEY: enabled}}), encoding="utf-8")
    return root


def _ue_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ue"
    repo.mkdir(exist_ok=True)
    (repo / "game.uproject").write_text("{}", encoding="utf-8")
    return repo


def _plain_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "plain"
    repo.mkdir()
    return repo


def _call(home: Path, repo: Path, event: str = "UserPromptSubmit", **env) -> dict:
    payload_env = {"CLAUDE_HOME": str(home), **env}
    return nag._handler({"payload": {"hook_event_name": event, "cwd": str(repo), "env": payload_env}})


@pytest.mark.parametrize("event", ["SessionStart", "UserPromptSubmit"])
def test_enabled_plugin_in_ue_repo_returns_nag_for_event(tmp_path: Path, event: str) -> None:
    home = tmp_path / "home"
    _plugin(home)
    out = _call(home, _ue_repo(tmp_path), event)
    assert out["hookSpecificOutput"]["hookEventName"] == event
    assert NAG_TEXT in out["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_flat_params_shape_is_read_too(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home)
    out = nag._handler({"hook_event_name": "SessionStart", "cwd": str(_ue_repo(tmp_path)), "env": {"CLAUDE_HOME": str(home)}})
    assert NAG_TEXT in out["hookSpecificOutput"]["additionalContext"]


def test_nag_carries_the_use_example_game_repo_first_line_once(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import EXAMPLE_GAME_REPO_FIRST_LINE

    home = tmp_path / "home"
    _plugin(home)
    text = _call(home, _ue_repo(tmp_path))["hookSpecificOutput"]["additionalContext"]
    assert text.count(EXAMPLE_GAME_REPO_FIRST_LINE) == 1
    assert NAG_TEXT in text


def test_first_line_not_duplicated_when_plugin_nag_has_it(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import EXAMPLE_GAME_REPO_FIRST_LINE

    home = tmp_path / "home"
    _plugin(home, lib_src=LIB_SRC.replace("'RESEARCH FIRST (stub)'", repr(EXAMPLE_GAME_REPO_FIRST_LINE)))
    text = _call(home, _ue_repo(tmp_path))["hookSpecificOutput"]["additionalContext"]
    assert text.count(EXAMPLE_GAME_REPO_FIRST_LINE) == 1


def test_non_ue_repo_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home)
    assert _call(home, _plain_repo(tmp_path)) == {}


def test_plugin_disabled_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home, enabled=False)
    assert _call(home, _ue_repo(tmp_path)) == {}


def test_plugin_absent_from_enabled_plugins_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home)
    (home / "settings.json").write_text(json.dumps({"enabledPlugins": {}}), encoding="utf-8")
    assert _call(home, _ue_repo(tmp_path)) == {}


def test_plugin_not_installed_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"enabledPlugins": {KEY: True}}), encoding="utf-8")
    assert _call(home, _ue_repo(tmp_path)) == {}


def test_install_path_absent_resolves_through_marketplace_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home, via="cache-gone")
    out = _call(home, _ue_repo(tmp_path))
    assert NAG_TEXT in out["hookSpecificOutput"]["additionalContext"]


def test_other_events_get_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home)
    assert _call(home, _ue_repo(tmp_path), "PreToolUse") == {}
    assert _call(home, _ue_repo(tmp_path), "") == {}


def test_kill_switch_read_from_payload_env_not_os_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    _plugin(home)
    repo = _ue_repo(tmp_path)
    monkeypatch.setenv("HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED", "0")
    assert _call(home, repo, HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED="1") == {}
    monkeypatch.setenv("HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED", "1")
    assert NAG_TEXT in _call(home, repo)["hookSpecificOutput"]["additionalContext"]


def test_force_env_value_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    _plugin(home)
    plain, ue = _plain_repo(tmp_path), _ue_repo(tmp_path)
    for value in ("0", "1"):
        monkeypatch.setenv("EXAMPLE_GAME_REPO_MCP_FORCE", value)
        assert _call(home, plain, EXAMPLE_GAME_REPO_MCP_FORCE=value) == {}
        assert NAG_TEXT in _call(home, ue, EXAMPLE_GAME_REPO_MCP_FORCE=value)["hookSpecificOutput"]["additionalContext"]
    assert os.environ["EXAMPLE_GAME_REPO_MCP_FORCE"] == "1"


def test_project_dir_env_outranks_cwd(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home)
    out = _call(home, _plain_repo(tmp_path), CLAUDE_PROJECT_DIR=str(_ue_repo(tmp_path)))
    assert NAG_TEXT in out["hookSpecificOutput"]["additionalContext"]


def test_home_falls_back_to_forwarded_home_dot_claude(tmp_path: Path) -> None:
    fake_home = tmp_path / "userhome"
    _plugin(fake_home / ".claude")
    payload = {"hook_event_name": "SessionStart", "cwd": str(_ue_repo(tmp_path)), "env": {"HOME": str(fake_home)}}
    assert NAG_TEXT in nag._handler({"payload": payload})["hookSpecificOutput"]["additionalContext"]


def test_no_home_in_payload_env_gets_no_advisory(tmp_path: Path) -> None:
    payload = {"hook_event_name": "SessionStart", "cwd": str(_ue_repo(tmp_path)), "env": {}}
    assert nag._handler({"payload": payload}) == {}


def test_lib_raising_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home, lib_src="raise RuntimeError('boom')\n")
    assert _call(home, _ue_repo(tmp_path)) == {}
    home2 = tmp_path / "home2"
    _plugin(home2, lib_src="NAG_TEXT = 'x'\ndef is_ue_project(root):\n    raise RuntimeError('boom')\n")
    assert _call(home2, _ue_repo(tmp_path)) == {}


def test_lib_calling_sys_exit_gets_no_advisory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _plugin(home, lib_src="import sys\nsys.exit(3)\n")
    assert _call(home, _ue_repo(tmp_path)) == {}
    home2 = tmp_path / "home2"
    _plugin(home2, lib_src="NAG_TEXT = 'x'\ndef is_ue_project(root):\n    raise SystemExit(1)\n")
    assert _call(home2, _ue_repo(tmp_path)) == {}


def test_lib_is_private_named_cached_and_reloaded_on_sibling_edit(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _plugin(home)
    repo = _ue_repo(tmp_path)
    scripts = root / "hooks" / "scripts"
    sibling = scripts / "ue_job_shapes.py"
    sibling.write_text("# v1\n", encoding="utf-8")
    _call(home, repo)
    first = next(iter(nag._cache.values()))[1]
    _call(home, repo)
    assert next(iter(nag._cache.values()))[1] is first
    assert "ue_research_first_lib" not in sys.modules
    os.utime(sibling, ns=(1_000_000_000_000, 1_000_000_000_000))
    _call(home, repo)
    assert next(iter(nag._cache.values()))[1] is not first


def test_op_is_registered_and_scoped() -> None:
    from coordinator_core import hooks
    from coordinator_core.authz.classification import OpClass, classify
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP
    from coordinator_core.warm.hook_http import FORWARDED_ENV_NAMES

    name = "hooks.holodeck_research_first_nag"
    assert OP_MODULE_MAP[name] == "coordinator_core.hooks.ue_research_first"
    assert _OP_KEY_SCOPE[name] == "none"
    assert "coordinator_core.hooks.ue_research_first" in hooks._EAGER_HOOK_MODULES
    assert classify(name) == OpClass.COMPUTE_ONLY
    assert "HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED" in FORWARDED_ENV_NAMES
    assert "EXAMPLE_GAME_REPO_MCP_FORCE" not in FORWARDED_ENV_NAMES
