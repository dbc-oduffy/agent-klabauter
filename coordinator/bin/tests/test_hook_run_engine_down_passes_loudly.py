
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def hook_run(monkeypatch):
    spec = importlib.util.spec_from_file_location("hook_run_under_test", _BIN / "hook-run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    if str(_BIN / "lib") not in sys.path:
        monkeypatch.syspath_prepend(str(_BIN / "lib"))
    import cc_invoke

    def _unreachable():
        raise RuntimeError("no dispatch engine on this path")

    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", _unreachable)
    return mod


def _run(mod, monkeypatch, event):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    code = mod.main(["hook-run", "hooks.preuse_bash_dispatch"])
    return code, json.loads(sys.stdout.getvalue())


def test_engine_down_passes_loudly_on_a_blocking_event(hook_run, monkeypatch):
    code, body = _run(hook_run, monkeypatch, {"hook_event_name": "PreToolUse"})

    assert code == 0
    assert "guard did not run" in body["systemMessage"]
    hso = body["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hso
    assert "did not run" in hso["additionalContext"]


@pytest.fixture
def settings_home(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path / "state" / "door-fail-open.log"


@pytest.mark.parametrize("event", ["Stop", "SubagentStop"])
def test_engine_down_on_a_continuation_event_never_feeds_context(hook_run, monkeypatch, settings_home, event):
    code, body = _run(hook_run, monkeypatch, {"hook_event_name": event, "session_id": "s1"})

    assert code == 0
    assert "additionalContext" not in json.dumps(body)
    assert "decision" not in body
    assert "guard did not run" in body["systemMessage"]
    assert "was not found or is not running" in body["systemMessage"]
    assert str(settings_home) in body["systemMessage"]
    assert "no dispatch engine on this path" in settings_home.read_text()
    assert "no dispatch engine on this path" not in body["systemMessage"]


def test_engine_down_looked_in_names_the_configured_engine_root(hook_run, monkeypatch, settings_home):
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", "/nonexistent-engine")
    _, body = _run(hook_run, monkeypatch, {"hook_event_name": "Stop"})

    assert "(looked in /nonexistent-engine)" in body["systemMessage"]


def test_engine_down_import_failure_says_broken_not_missing(hook_run, monkeypatch, settings_home):
    import cc_invoke

    def _broken():
        raise ImportError("cannot import name 'x'")

    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", _broken)
    _, body = _run(hook_run, monkeypatch, {"hook_event_name": "Stop"})

    assert "broken or too old" in body["systemMessage"]


def test_engine_down_repeat_in_a_session_is_one_short_line(hook_run, monkeypatch, settings_home):
    event = {"hook_event_name": "Stop", "session_id": "s1"}
    _, first = _run(hook_run, monkeypatch, event)
    _, again = _run(hook_run, monkeypatch, event)
    _, other = _run(hook_run, monkeypatch, {**event, "session_id": "s2"})

    assert "again" in again["systemMessage"]
    assert len(again["systemMessage"]) < len(first["systemMessage"]) - 100
    assert other["systemMessage"] == first["systemMessage"]


def test_engine_down_context_is_a_pointer_to_the_log_not_the_detail(hook_run, monkeypatch, settings_home):
    _, body = _run(hook_run, monkeypatch, {"hook_event_name": "PostToolUse"})

    context = body["hookSpecificOutput"]["additionalContext"]
    assert "no dispatch engine on this path" not in context
    assert str(settings_home) in context
    assert len(context.encode("utf-8")) <= 300


def test_session_end_carries_no_hook_specific_output(hook_run, monkeypatch):
    code, body = _run(hook_run, monkeypatch, {"hook_event_name": "SessionEnd"})

    assert code == 0
    assert "hookSpecificOutput" not in body
    assert "guard did not run" in body["systemMessage"]
