"""codex_windowsapps_heal: stale WindowsApps OpenAI.Codex_ rewrite, off-Windows no-op, idempotence."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.install import codex_windowsapps_heal as heal_mod

OLD = "OpenAI.Codex_26.1117.4957.0_x64__2p2nqsd0c76g0"
NEW = "OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0"
INSTALL = "C:\\Program Files\\WindowsApps\\" + NEW

CONFIG = (
    'model = "x"\n\n'
    "[mcp_servers.node_repl]\n"
    'command = "C:\\\\Program Files\\\\WindowsApps\\\\' + OLD + '\\\\app\\\\node.exe"\n\n'
    "[mcp_servers.project-rag]\n"
    'url = "http://127.0.0.1:8767/mcp"\n'
)
MCP_JSON = json.dumps({"mcpServers": {"cua_repl": {"command": "C:\\Program Files\\WindowsApps\\" + OLD + "\\app\\cua.exe"}}})


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


def _plant(home: Path) -> tuple[Path, Path]:
    cfg = home / ".codex" / "config.toml"
    mcp = home / ".codex" / "plugins" / "cache" / "openai-bundled" / "unified-computer-use" / "1.0" / ".mcp.json"
    mcp.parent.mkdir(parents=True)
    cfg.write_bytes(CONFIG.encode())
    mcp.write_bytes(MCP_JSON.encode())
    return cfg, mcp


def _env(home: Path) -> dict:
    return {"USERPROFILE": str(home), "HOME": str(home)}


def test_windows_rewrites_both_files_to_install_location(tmp_path: Path) -> None:
    cfg, mcp = _plant(tmp_path)
    result = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert set(result.changed) == {cfg, mcp}
    assert OLD not in cfg.read_text() and OLD not in mcp.read_text()
    assert "C:\\\\Program Files\\\\WindowsApps\\\\" + NEW in cfg.read_text()
    assert json.loads(mcp.read_text())["mcpServers"]["cua_repl"]["command"] == INSTALL + "\\app\\cua.exe"


def test_foreign_example_retrieval_repo_entry_untouched(tmp_path: Path) -> None:
    cfg, _ = _plant(tmp_path)
    heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert '[mcp_servers.project-rag]\nurl = "http://127.0.0.1:8767/mcp"\n' in cfg.read_text()
    assert cfg.read_text().startswith('model = "x"\n')


def test_rerun_is_idempotent(tmp_path: Path) -> None:
    cfg, mcp = _plant(tmp_path)
    heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    first = (cfg.read_bytes(), mcp.read_bytes())
    second = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert second.changed == ()
    assert (cfg.read_bytes(), mcp.read_bytes()) == first


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_off_windows_is_byte_identical_and_never_resolves(tmp_path: Path, platform: str) -> None:
    cfg, mcp = _plant(tmp_path)

    def _boom() -> str:
        raise AssertionError("resolver must not run off Windows")

    result = heal_mod.heal(tmp_path, _env(tmp_path), platform, _boom)
    assert result.changed == ()
    assert cfg.read_bytes() == CONFIG.encode()
    assert mcp.read_bytes() == MCP_JSON.encode()


def test_unresolved_install_location_leaves_files(tmp_path: Path) -> None:
    cfg, mcp = _plant(tmp_path)
    result = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: None)
    assert result.changed == () and result.notes
    assert cfg.read_bytes() == CONFIG.encode() and mcp.read_bytes() == MCP_JSON.encode()


def test_absent_codex_home_is_quiet_noop(tmp_path: Path) -> None:
    result = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert result == heal_mod.HealResult()


def test_codex_home_env_overrides_home(tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    cfg = other / "config.toml"
    other.mkdir()
    cfg.write_bytes(CONFIG.encode())
    env = {**_env(tmp_path), "CODEX_HOME": str(other)}
    assert heal_mod.heal(tmp_path, env, "win32", lambda: INSTALL).changed == (cfg,)


def test_mutation_switch_refusal_is_reported_not_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _plant(tmp_path)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    result = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert result.changed == () and result.notes
    assert cfg.read_bytes() == CONFIG.encode()


def test_files_with_a_byte_order_mark_are_healed_and_keep_it(tmp_path: Path) -> None:
    cfg, mcp = _plant(tmp_path)
    bom = b"\xef\xbb\xbf"
    cfg.write_bytes(bom + CONFIG.encode())
    mcp.write_bytes(bom + MCP_JSON.encode())
    result = heal_mod.heal(tmp_path, _env(tmp_path), "win32", lambda: INSTALL)
    assert set(result.changed) == {cfg, mcp}
    assert cfg.read_bytes().startswith(bom) and mcp.read_bytes().startswith(bom)


def _must_not_resolve() -> str:
    raise AssertionError("resolver must not run when no referenced path is missing")


@pytest.mark.parametrize("error", [None, PermissionError])
def test_present_or_uncheckable_paths_never_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error) -> None:
    cfg, mcp = _plant(tmp_path)

    def _stat(path: str) -> None:
        if error:
            raise error(path)

    monkeypatch.setattr(heal_mod, "os", SimpleNamespace(stat=_stat, environ={}))
    assert heal_mod.heal(tmp_path, _env(tmp_path), "win32", _must_not_resolve) == heal_mod.HealResult()
    assert cfg.read_bytes() == CONFIG.encode() and mcp.read_bytes() == MCP_JSON.encode()


def test_referenced_packages_reads_decoded_config_and_plugin_json(tmp_path: Path) -> None:
    cfg, _ = _plant(tmp_path)
    assert heal_mod.referenced_packages(cfg.parent) == frozenset({OLD})
    assert heal_mod.referenced_packages(tmp_path / "absent") == frozenset()


def test_default_entry_main_heals_ambient_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    cfg, mcp = _plant(tmp_path)
    monkeypatch.setattr(heal_mod.sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(heal_mod, "resolve_install_location", lambda: INSTALL)
    assert heal_mod.main() == 0
    assert OLD not in cfg.read_text() and OLD not in mcp.read_text()
    assert "rewrote" in capsys.readouterr().out
