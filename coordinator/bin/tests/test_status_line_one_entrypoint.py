"""Every host family on every OS is configured to call the one installed status-line door, and nothing else."""
from __future__ import annotations

import importlib.util
import json
import shlex
import tomllib
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "unimatrix-install.py"
_spec = importlib.util.spec_from_file_location("unimatrix_install_one_entrypoint", _SRC)
ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ui)

HOME = {"nt": "C:/Users/me/.coordinator-claude-settings", "posix": "/home/me/.coordinator-claude-settings"}
DOOR = {"nt": HOME["nt"] + "/bin/statusline.exe", "posix": HOME["posix"] + "/bin/statusline"}

# The forms measured on the fleet boxes before the door: each must converge on the canonical command.
DRIFT = {
    "machine-a-grok-cmd": "C:/Users/me/.grok/coordinator-tui-status.cmd",
    "gipsy-launcher": "/usr/bin/python3 /home/me/.coordinator-claude-settings/unimatrix/unimatrix-tui-status-launch.py "
                      "/home/me/claude-klabauter {host}",
    "mac-inline-runpy": f'/opt/homebrew/bin/python3 -c "{ui._LEGACY_TUI_STATUS_BOOT}" /Users/me/claude-klabauter {{host}}',
    "bare-module": "/usr/bin/python3 -m coordinator_core.tui_status {host}",
}
CODEX_DRIFT = {
    "machine-a": ["model-with-reasoning", "context-remaining", "context-used", "five-hour-limit", "weekly-limit",
                "current-dir", "project-root", "git-branch", "thread-name", "session-id"],
    "machine-b": ["model", "reasoning", "context-remaining", "five-hour-limit", "weekly-limit", "current-dir",
                  "git-branch", "thread-name", "codex-version"],
    "gipsy": ["thread-name"],
}


@pytest.fixture(params=["nt", "posix"])
def box(request, monkeypatch):
    plat = request.param
    monkeypatch.setattr(ui, "settings_home", lambda: Path(HOME[plat]))
    real_door = ui.status_line_door
    monkeypatch.setattr(ui, "status_line_door", lambda platform=None: real_door(plat))
    monkeypatch.setattr(ui, "_grok_cmd_form", lambda host, platform=None: host == "grok" and plat == "nt")
    return plat


def _seeded(host, cfg_dir, form):
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if host == "grok":
        cfg = cfg_dir / "config.toml"
        cfg.write_text('x = 1\n[ui.status_line]\ntype = "command"\ncommand = ' + json.dumps(form) + "\n")
        return cfg, lambda: tomllib.loads(cfg.read_text())["ui"]["status_line"]["command"]
    cfg = cfg_dir / "settings.json"
    cfg.write_text(json.dumps({"theme": "dark", "statusLine": {"type": "command", "command": form}}))
    return cfg, lambda: json.loads(cfg.read_text())["statusLine"]["command"]


def _assert_door(host, plat, cmd, cfg_dir):
    assert "python" not in cmd.lower() and "klabauter" not in cmd and "coordinator_core" not in cmd
    if host == "grok" and plat == "nt":
        script = cfg_dir / ui.GROK_STATUS_SCRIPT
        assert cmd == script.as_posix()
        assert script.read_bytes().decode() == f'@echo off\r\n"{DOOR["nt"]}" grok\r\n'
    else:
        assert shlex.split(cmd) == [DOOR[plat], host]


@pytest.mark.parametrize("host", ["grok", "agy"])
@pytest.mark.parametrize("drift", sorted(DRIFT))
def test_every_host_os_and_measured_drift_converges_on_the_door(box, host, drift, tmp_path):
    cfg_dir = tmp_path / host
    form = DRIFT[drift].format(host=host)
    if drift == "machine-a-grok-cmd":
        if host != "grok":
            pytest.skip("the .cmd indirection is Grok's only")
        form = (cfg_dir / ui.GROK_STATUS_SCRIPT).as_posix()
        cfg_dir.mkdir(parents=True)
        (cfg_dir / ui.GROK_STATUS_SCRIPT).write_text(
            '@echo off\r\n"C:\\Python312\\python.exe" "C:\\u\\unimatrix-tui-status-launch.py" "C:\\dev\\claude-klabauter" grok\r\n')  # abs-path-ok: carve-out=coordinator-bin-tests-statusline-door-mirror-fixtures
    cfg, read = _seeded(host, cfg_dir, form)
    assert ui.seed_host_status_line(cfg, host) in {"updated", "present"}
    _assert_door(host, box, read(), cfg_dir)
    assert ui.seed_host_status_line(cfg, host) == "present"


@pytest.mark.parametrize("host", ["grok", "agy"])
def test_fresh_install_on_every_os_writes_the_door(box, host, tmp_path):
    cfg_dir = tmp_path / host
    cfg = cfg_dir / ("config.toml" if host == "grok" else "settings.json")
    assert ui.seed_host_status_line(cfg, host) == "created"
    cmd = (tomllib.loads(cfg.read_text())["ui"]["status_line"]["command"] if host == "grok"
           else json.loads(cfg.read_text())["statusLine"]["command"])
    _assert_door(host, box, cmd, cfg_dir)


@pytest.mark.parametrize("drift", sorted(CODEX_DRIFT))
def test_codex_footer_is_the_one_list_and_title_keeps_user_entries(drift, tmp_path):
    cfg = tmp_path / "config.toml"
    items = json.dumps(CODEX_DRIFT[drift])
    cfg.write_text(f'model = "m"\n[tui]\nstatus_line = {items}\nterminal_title = {items}\n')
    ui.seed_codex_status_line(cfg)
    ui.seed_codex_terminal_title(cfg)
    tui = tomllib.loads(cfg.read_text())["tui"]
    assert tui["status_line"] == ["thread-name"]
    assert tui["terminal_title"] == CODEX_DRIFT[drift]


PROCESS_LOAD_STOP_FOR = {"status-line": "test_a_python_status_line_put_back_fails_the_door_check"}


def test_a_python_status_line_put_back_fails_the_door_check(box, tmp_path):
    with pytest.raises(AssertionError):
        _assert_door("claude", box, DRIFT["bare-module"].format(host="claude"), tmp_path)
