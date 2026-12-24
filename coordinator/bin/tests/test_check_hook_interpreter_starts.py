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

    def run(event: str | None = None, command: str = "", raw: str | None = None, **entry) -> int:
        if raw is None:
            raw = json.dumps({"hooks": {event: [{"matcher": "Bash", "hooks": [{"command": command, **entry}]}]}})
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


_ROUTE = "/s/bin/hook-run --stdin-hook hooks.foreign_hook"


@pytest.mark.parametrize("event", ["PreToolUse", "UserPromptSubmit"])
def test_on_failure_block_with_two_scripts_is_a_finding(check, capsys, event) -> None:
    assert check(event, f"{_ROUTE} /p/a.py /p/b.py --repeatable", onFailure="block") == 1
    out = capsys.readouterr().out
    assert "onFailure: block names 2 scripts" in out
    assert f"event: {event}  matcher: Bash" in out


@pytest.mark.parametrize(
    "command, entry",
    [
        (f"{_ROUTE} /p/a.py --repeatable", {"onFailure": "block"}),
        (f"{_ROUTE} /p/a.py /p/b.py --repeatable", {}),
        (f"{_ROUTE} /p/a.py /p/b.py --repeatable", {"onFailure": "allow"}),
        (f"{_ROUTE} /p/a.py /p/b.py", {"onFailure": "block"}),
        ("/s/bin/hook-run --advisory --stdin-hook hooks.foreign_hook /p/a.py /p/b.py --repeatable", {"onFailure": "block"}),
    ],
)
def test_on_failure_rows_that_name_one_script_or_do_not_block_are_clean(check, command, entry) -> None:
    assert check("PreToolUse", command, **entry) == 0


@pytest.mark.parametrize(
    "command, reported",
    [
        (f"{_ROUTE} /p/a.py", True),
        (f"{_ROUTE} /p/a.py strict --repeatable", True),
        (f"{_ROUTE} -- python3 /p/a.py --repeatable", True),
        (f"{_ROUTE} /p/a.py --repeatable", False),
        (f"{_ROUTE} /p/a.py /p/b.py --repeatable", False),
        ("/s/bin/hook-run --advisory --stdin-hook hooks.foreign_hook /p/a.py", False),
    ],
)
def test_direct_start_is_reported_only_for_a_line_no_host_takes(check, capsys, command, reported) -> None:
    assert check("PreToolUse", command) == 0
    out = capsys.readouterr().out
    assert ("starts directly" in out) is reported
    if reported:
        assert "--repeatable" in out.split("info:", 1)[1].splitlines()[0]


def test_broken_source_exits_2(check, capsys):
    assert check(raw="{broken") == 2
    assert "unreadable:" in capsys.readouterr().err
