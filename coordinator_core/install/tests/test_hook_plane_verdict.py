"""Tests for the stdlib-only hook-plane verdict module, over tmp fixtures only."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from coordinator_core.install import hook_plane_verdict as hpv

TEN_KEYS = {
    "settings_path",
    "hooks_registered",
    "hook_delivery",
    "hook_event_count",
    "settings_read_error",
    "plugin_hooks",
    "content_root_resolves",
    "content_root_rungs",
    "registry_read_errors",
    "content_root_bin_dir",
    "content_root_bin_resolves",
}
KEY = "coord@market"
POINTER = ".coordinator-content-root"
REGISTRY_KEY = "repos.content_root"


def _json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _plugin(tmp_path: Path, hooks_json, *, files=()) -> Path:
    root = tmp_path / "plugin"
    _json(root / ".claude-plugin" / "plugin.json", {"name": "coord"})
    _json(root / ".claude-plugin" / "marketplace.json", {"name": "market"})
    if hooks_json is not None:
        _json(root / "hooks" / "hooks.json", hooks_json)
    for rel in files:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("", encoding="utf-8")
    return root


def _record(home: Path, install_path: Path) -> None:
    _json(
        home / "plugins" / "installed_plugins.json",
        {"plugins": {KEY: [{"installPath": str(install_path)}]}},
    )


def _hooks(command: str) -> dict:
    return {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}


def test_ac1_module_imports_only_stdlib():
    tree = ast.parse(Path(hpv.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add((node.module or "").split(".")[0])
    assert names
    assert names <= set(sys.stdlib_module_names), names - set(sys.stdlib_module_names)


@pytest.mark.parametrize(
    "settings_hooks,plugin_on,expected",
    [(False, False, "none"), (True, False, "settings"), (False, True, "plugin"), (True, True, "both")],
)
def test_ac4_delivery_combinations_and_ten_keys(tmp_path, settings_hooks, plugin_on, expected):
    home = tmp_path / "home"
    root = _plugin(
        tmp_path,
        _hooks("python3 ${CLAUDE_PLUGIN_ROOT}/hooks/run.py"),
        files=["hooks/run.py"],
    )
    _record(home, root)
    settings: dict = {"enabledPlugins": {KEY: plugin_on}}
    if settings_hooks:
        settings["hooks"] = {"Stop": [{"hooks": []}]}
    _json(home / "settings.json", settings)
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=root, settings_home=None)
    assert set(plane) == TEN_KEYS
    assert plane["hook_delivery"] == expected
    assert plane["hooks_registered"] is (expected != "none")
    assert "_delivered" not in plane["plugin_hooks"]


def test_content_root_rungs(tmp_path):
    home = tmp_path / "home"
    sh = tmp_path / "sh"
    ml = sh / "machine-local"
    ml.mkdir(parents=True)

    def derive():
        return hpv.derive_hook_plane(claude_home=home, plugin_root=None, settings_home=sh)

    plane = derive()
    assert plane["content_root_resolves"] is False
    assert plane["content_root_bin_dir"] is None

    home.mkdir()
    (home / POINTER).write_text("/home-pointer\n", encoding="utf-8")
    plane = derive()
    assert plane["content_root_resolves"] is True
    assert plane["content_root_bin_dir"] == str(Path("/home-pointer") / "coordinator" / "bin")

    (ml / POINTER).write_text("/settings-file\n", encoding="utf-8")
    assert derive()["content_root_bin_dir"] == str(Path("/settings-file") / "coordinator" / "bin")

    (ml / "registry.toml").write_text(f'"{REGISTRY_KEY}" = \'/registry\'\n', encoding="utf-8")
    plane = derive()
    assert plane["content_root_rungs"][f"registry {REGISTRY_KEY}"] == "/registry"
    assert plane["content_root_bin_dir"] == str(Path("/registry") / "coordinator" / "bin")

    (ml / "registry.local.toml").write_text(f'"{REGISTRY_KEY}" = \'/local\'\n', encoding="utf-8")
    assert derive()["content_root_rungs"][f"registry {REGISTRY_KEY}"] == "/local"


def test_no_settings_home_uses_placeholder_rung(tmp_path):
    plane = hpv.derive_hook_plane(claude_home=tmp_path, plugin_root=None, settings_home=None)
    assert f"<settings-home>/machine-local/{POINTER}" in plane["content_root_rungs"]
    assert plane["settings_read_error"] is not None


def test_bin_dir_resolves_when_present(tmp_path):
    content = tmp_path / "content"
    (content / "coordinator" / "bin").mkdir(parents=True)
    (tmp_path / POINTER).write_text(str(content), encoding="utf-8")
    plane = hpv.derive_hook_plane(claude_home=tmp_path, plugin_root=None, settings_home=None)
    assert plane["content_root_bin_resolves"] is True


def test_plugin_root_none_never_raises(tmp_path):
    result = hpv.plugin_hook_delivery({}, claude_home=tmp_path, plugin_root=None)
    assert result["armed"] is False
    assert result["reason"] == "no plugin root resolved"
    plane = hpv.derive_hook_plane(claude_home=tmp_path, plugin_root=None, settings_home=None)
    assert plane["plugin_hooks"]["reason"] == "no plugin root resolved"


def test_manifest_naming_absent_file_is_not_armed(tmp_path):
    home = tmp_path / "home"
    root = _plugin(tmp_path, _hooks("python3 ${CLAUDE_PLUGIN_ROOT}/hooks/gone.py"))
    _record(home, root)
    result = hpv.plugin_hook_delivery(
        {"enabledPlugins": {KEY: True}}, claude_home=home, plugin_root=root
    )
    assert result["armed"] is False
    assert result["missing_files"] == ["hooks/gone.py"]
    assert "absent file" in result["reason"]


def test_quoted_path_with_space_keeps_full_tail(tmp_path):
    home = tmp_path / "home"
    root = _plugin(
        tmp_path,
        _hooks('python3 "${CLAUDE_PLUGIN_ROOT}/my hooks/run one.py"'),
        files=["my hooks/run one.py"],
    )
    _record(home, root)
    result = hpv.plugin_hook_delivery(
        {"enabledPlugins": {KEY: True}}, claude_home=home, plugin_root=root
    )
    assert result["armed"] is True
    assert result["_delivered"] == {"SessionStart": {"my hooks/run one.py"}}
    assert hpv.hook_identities({"command": 'python3 "/x/my hooks/run one.py"'}) == {
        "my hooks/run one.py"
    }


def test_backslash_hook_command_is_normalised():
    assert hpv.script_tail("C:\\plug\\hooks\\run.py") == "hooks/run.py"
    assert hpv.script_tail("notes.txt") is None
    quoted = {"command": 'python3 "${CLAUDE_PLUGIN_ROOT}\\hooks\\run.py"'}
    assert hpv.hook_identities(quoted) == {"hooks/run.py"}


def test_unbalanced_quote_falls_back_to_split():
    assert hpv.shlex_pieces('python3 "a/b.py') == ["python3", '"a/b.py']


def test_http_hook_identity():
    assert hpv.hook_identities({"type": "http", "url": "http://h/x"}) == {"url:http://h/x"}
    assert hpv.hook_identities({"type": "http"}) == set()


def test_plugin_record_key_raises_on_missing_name(tmp_path):
    root = tmp_path / "p"
    _json(root / ".claude-plugin" / "plugin.json", {})
    _json(root / ".claude-plugin" / "marketplace.json", {"name": "m"})
    with pytest.raises(ValueError):
        hpv.plugin_record_key(root)


def test_status_line_and_problems():
    armed = {"hook_delivery": "plugin", "hooks_registered": True, "content_root_resolves": True}
    assert hpv.hook_plane_status_line(armed) == "HOOK PLANE: ARMED (delivery: plugin)"
    assert (
        hpv.hook_plane_status_line(armed, extra_failure="commit hook: MISSING")
        == "HOOK PLANE: UNARMED (delivery: plugin; commit hook: MISSING)"
    )
    assert hpv.hook_plane_status_line(None) == "HOOK PLANE: UNARMED (delivery: unknown)"
    assert hpv.hook_plane_problems(armed) == []
    bad = {
        "hook_delivery": "none",
        "hooks_registered": False,
        "content_root_resolves": False,
        "settings_path": "s.json",
        "settings_read_error": "OSError: x",
        "plugin_hooks": {"reason": "nope"},
    }
    problems = hpv.hook_plane_problems(bad)
    assert len(problems) == 2
    assert "(OSError: x)" in problems[0] and "(nope)" in problems[0]
    assert hpv.hook_plane_status_line(bad).startswith("HOOK PLANE: UNARMED")


def test_content_root_bin_dir_resolves_on_flat_mirror(tmp_path):
    flat = tmp_path / "flat"
    (flat / ".claude-plugin").mkdir(parents=True)
    (flat / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    (flat / "bin").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / POINTER).write_text(f"{flat}\n", encoding="utf-8")
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=None, settings_home=None)
    assert plane["content_root_bin_dir"] == str(flat / "bin")
    assert plane["content_root_bin_resolves"] is True


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_plane(tmp_path: Path, port: int) -> dict:
    home = tmp_path / "home"
    root = _plugin(
        tmp_path,
        {"hooks": {"PreCompact": [{"hooks": [{"type": "http", "url": f"http://127.0.0.1:{port}/hook/x"}]}]}},
    )
    _record(home, root)
    _json(home / "settings.json", {"enabledPlugins": {KEY: True}})
    (home / POINTER).write_text("/pointed\n", encoding="utf-8")
    return hpv.derive_hook_plane(claude_home=home, plugin_root=root, settings_home=None)


def test_plugin_hooks_record_http_ports(tmp_path):
    assert _http_plane(tmp_path, 47623)["plugin_hooks"]["http_ports"] == [47623]


def test_dark_http_port_makes_verdict_unarmed(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    plane = _http_plane(tmp_path, _free_port())
    line = hpv.hook_plane_status_line(plane)
    assert line.startswith("HOOK PLANE: UNARMED")
    assert "accepts no connection" in line


def test_dark_port_outside_a_session_is_armed_with_qualifier(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    line = hpv.hook_plane_status_line(_http_plane(tmp_path, _free_port()))
    assert line == "HOOK PLANE: ARMED (delivery: plugin; forwarder starts at session start, not probed)"


def test_cloud_boot_probes(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert "accepts no connection" in hpv.hook_plane_status_line(_http_plane(tmp_path, _free_port()))


def test_listening_http_port_stays_armed(tmp_path, monkeypatch):
    import socket

    monkeypatch.setenv("CLAUDECODE", "1")

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        plane = _http_plane(tmp_path, srv.getsockname()[1])
        assert hpv.hook_plane_status_line(plane) == "HOOK PLANE: ARMED (delivery: plugin)"


def test_no_http_hook_means_no_probe(tmp_path):
    plane = {"hook_delivery": "plugin", "hooks_registered": True, "content_root_resolves": True}
    assert hpv.forwarder_dark_reason(plane) is None


def test_registry_key_resolves(tmp_path):
    sh = tmp_path / "sh"
    ml = sh / "machine-local"
    ml.mkdir(parents=True)
    (ml / "registry.toml").write_text(f'"{REGISTRY_KEY}" = \'/registered\'\n', encoding="utf-8")
    plane = hpv.derive_hook_plane(claude_home=tmp_path / "home", plugin_root=None, settings_home=sh)
    assert plane["content_root_resolves"] is True
    assert plane["content_root_rungs"][f"registry {REGISTRY_KEY}"] == "/registered"


def _block_tomllib(monkeypatch):
    """Simulate a pre-3.11 interpreter: `import tomllib` raises ModuleNotFoundError."""
    monkeypatch.setitem(sys.modules, "tomllib", None)


def test_missing_tomllib_is_a_registry_error_not_an_absent_rung(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    sh = tmp_path / "sh"
    ml = sh / "machine-local"
    ml.mkdir(parents=True)
    (ml / "registry.toml").write_text(f"\"{REGISTRY_KEY}\" = '/registry'\n", encoding="utf-8")
    _block_tomllib(monkeypatch)
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=None, settings_home=sh)
    assert plane["content_root_resolves"] is False
    assert len(plane["registry_read_errors"]) == 1
    assert "tomllib unavailable" in plane["registry_read_errors"][0]
    problems = hpv.hook_plane_problems(plane)
    assert any(p.startswith("registry unreadable: ") for p in problems)
    assert not any("resolves through no rung" in p for p in problems)


def test_unparseable_registry_is_reported_and_other_file_still_read(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    sh = tmp_path / "sh"
    ml = sh / "machine-local"
    ml.mkdir(parents=True)
    (ml / "registry.local.toml").write_text("not = = toml", encoding="utf-8")
    (ml / "registry.toml").write_text(f"\"{REGISTRY_KEY}\" = '/registry'\n", encoding="utf-8")
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=None, settings_home=sh)
    assert plane["content_root_rungs"][f"registry {REGISTRY_KEY}"] == "/registry"
    assert any("registry.local.toml" in e for e in plane["registry_read_errors"])
    assert hpv.hook_plane_problems(plane)[-1].startswith("registry unreadable: ")


def test_absent_registry_files_are_not_errors(tmp_path):
    ml = tmp_path / "machine-local"
    ml.mkdir()
    assert hpv.read_registry(ml, REGISTRY_KEY) == (None, [])


def test_verdict_path_is_under_the_settings_home_machine_local(tmp_path):
    path = hpv.verdict_path(tmp_path, hpv.WORKSTATION_VERDICT_NAME)
    assert path == tmp_path / "machine-local" / "workstation-install-verdict.md"


def test_read_verdict_status_returns_the_first_line_or_none(tmp_path):
    assert hpv.read_verdict_status(tmp_path) is None
    assert hpv.read_verdict_status(None) is None
    path = hpv.verdict_path(tmp_path, hpv.WORKSTATION_VERDICT_NAME)
    path.parent.mkdir(parents=True)
    path.write_text("HOOK PLANE: UNARMED (delivery: none)\n\n- why\n", encoding="utf-8")
    assert hpv.read_verdict_status(tmp_path) == "HOOK PLANE: UNARMED (delivery: none)"


def _plugin_dir_box(tmp_path: Path, *, sentinel: bool, script: bool = True):
    home = tmp_path / "home"
    _json(home / "settings.json", {})
    (home / hpv._POINTER_NAME).write_text(str(tmp_path), encoding="utf-8")
    root = _plugin(
        tmp_path,
        _hooks("python3 ${CLAUDE_PLUGIN_ROOT}/hooks/run.py"),
        files=["hooks/run.py"] if script else [],
    )
    if sentinel:
        (tmp_path / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    return home, root


def test_plugin_dir_box_without_enabled_plugins_is_armed(tmp_path):
    home, root = _plugin_dir_box(tmp_path, sentinel=True)
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=root, settings_home=None)
    assert plane["hook_delivery"] == "plugin-dir"
    assert plane["plugin_hooks"]["via"] == "plugin-dir"
    assert hpv.hook_plane_status_line(plane).startswith("HOOK PLANE: ARMED (delivery: plugin-dir")


def test_no_sentinel_and_not_enabled_stays_unarmed(tmp_path):
    home, root = _plugin_dir_box(tmp_path, sentinel=False)
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=root, settings_home=None)
    assert plane["hook_delivery"] == "none"
    assert "not enabled" in plane["plugin_hooks"]["reason"]
    assert hpv.hook_plane_status_line(plane).startswith("HOOK PLANE: UNARMED")


def test_plugin_dir_box_with_absent_hook_file_stays_unarmed(tmp_path):
    home, root = _plugin_dir_box(tmp_path, sentinel=True, script=False)
    plane = hpv.derive_hook_plane(claude_home=home, plugin_root=root, settings_home=None)
    assert plane["plugin_hooks"]["armed"] is False
    assert hpv.hook_plane_status_line(plane).startswith("HOOK PLANE: UNARMED")


def _registered_marketplace(claude_home: Path, name: str, *plugins: str) -> None:
    location = claude_home / "plugins" / "marketplaces" / name
    _json(location / ".claude-plugin" / "marketplace.json", {"name": name, "plugins": [{"name": p} for p in plugins]})
    _json(claude_home / "plugins" / "known_marketplaces.json", {name: {"installLocation": str(location)}})


def test_registered_coordinator_plugin_key_names_only_a_shipped_plugin(tmp_path):
    claude_home = tmp_path / ".claude"
    assert hpv.registered_coordinator_plugin_key(claude_home, "game-dev") is None

    _registered_marketplace(claude_home, "my-coordinator", "coordinator", "game-dev")

    assert hpv.registered_coordinator_plugin_key(claude_home, "game-dev") == "game-dev@my-coordinator"
    assert hpv.registered_coordinator_plugin_key(claude_home, "web-dev") is None


def test_the_cache_segment_is_the_registered_marketplace_and_never_the_retired_one(tmp_path):
    claude_home = tmp_path / ".claude"
    assert hpv.coordinator_cache_segment(claude_home) == "agent-coordinator"

    _registered_marketplace(claude_home, "my-coordinator", "coordinator")
    assert hpv.coordinator_cache_segment(claude_home) == "my-coordinator"

    _registered_marketplace(claude_home, "coordinator-claude", "coordinator")
    assert hpv.registered_coordinator_marketplace(claude_home) is None
    assert hpv.coordinator_cache_segment(claude_home) == "agent-coordinator"
