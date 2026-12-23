"""check-hook-interpreter-starts: exit 0 clean, 1 with named findings, 2 on an unreadable source."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "check-hook-interpreter-starts.py"


@pytest.fixture
def check(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("check_hook_interpreter_starts_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr("coordinator_core.hook_registrations.managed_settings_dir", lambda: tmp_path / "managed")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()

    def run(event: str | None = None, command: str = "", raw: str | None = None) -> int:
        if raw is None:
            raw = json.dumps({"hooks": {event: [{"matcher": "Bash", "hooks": [{"command": command}]}]}})
        (home / "settings.json").write_text(raw, encoding="utf-8")
        return module.main(["--home", str(home), "--project", str(project)])

    return run


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse", "PostToolUseFailure"])
def test_per_tool_call_interpreter_hook_is_named(check, capsys, event):
    assert check(event, "python3 /p/h.py") == 1
    out = capsys.readouterr().out
    assert f"event: {event}  matcher: Bash" in out
    assert "command: python3 /p/h.py" in out
    assert "bin/hook-run\" --stdin-hook hooks.foreign_hook -- python3 \"/p/h.py\"" in out


def test_replacement_keeps_interpreter_and_arguments(check, capsys):
    assert check("PreToolUse", "py /p/h.py --x 'a b'") == 1
    assert "hooks.foreign_hook -- py \"/p/h.py\" --x \"a b\"" in capsys.readouterr().out


def test_interpreter_options_offer_no_replacement(check, capsys):
    assert check("PreToolUse", "python3 -u /p/h.py") == 1
    assert "replacement: none: hooks.foreign_hook cannot carry interpreter options" in capsys.readouterr().out


def test_non_python_interpreter_offers_no_replacement(check, capsys):
    assert check("PreToolUse", "node /p/h.js") == 1
    assert "replacement: none" in capsys.readouterr().out


def test_session_start_and_hook_run_are_clean(check):
    assert check("SessionStart", "python3 /p/h.py") == 0
    assert check("PreToolUse", "/s/bin/hook-run --stdin-hook hooks.foreign_hook /p/h.py") == 0


def test_broken_source_exits_2(check, capsys):
    assert check(raw="{broken") == 2
    assert "unreadable:" in capsys.readouterr().err
