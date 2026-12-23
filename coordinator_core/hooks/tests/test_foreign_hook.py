"""hooks.foreign_hook: what the door is answered, ticket reuse, the environment, and host pre-start."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import hook_registrations
from coordinator_core.hooks import event_dispatch, foreign_hook
from coordinator_core.warm import foreign_hook_host, server

_SECRET = "zz-secret-value-zz"


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    home, project, server = tmp_path / "home", tmp_path / "project", tmp_path / "server"
    project.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(foreign_hook_host, "_in_warm_engine", lambda: True)
    monkeypatch.setattr(foreign_hook_host, "_server_dir", lambda: server)
    hook_registrations._cache.clear()
    calls: list = []
    answers = {"submit": foreign_hook_host.Answer("done", 2, b"out", b"no")}

    def submit(*args):
        calls.append(args)
        return answers["submit"]

    monkeypatch.setattr(foreign_hook_host, "submit", submit)
    monkeypatch.setattr(foreign_hook_host, "result", lambda root, ticket: foreign_hook_host.Answer("running"))

    def plugin(version: str = "1.0.0") -> Path:
        root = home / "plugins" / "cache" / "market" / "demo" / version
        _write(root / ".claude-plugin" / "plugin.json", {"name": "demo"})
        _write(root / "scripts" / "h.py", "pass\n")
        command = '"/s/bin/hook-run" --stdin-hook hooks.foreign_hook "${CLAUDE_PLUGIN_ROOT}/scripts/h.py"'
        hooks = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command, "timeout": 7}]}]}
        _write(root / "hooks" / "hooks.json", {"hooks": hooks})
        _write(home / "settings.json", {"enabledPlugins": {"demo@market": True}})
        _write(home / "plugins" / "installed_plugins.json", {"plugins": {"demo@market": [{"installPath": str(root)}]}})
        return root

    def ask(script, ticket="a" * 32, **over) -> dict:
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}, "cwd": str(project)}
        request = {
            "ticket": ticket,
            "words": [str(script)],
            "env": {"CLAUDE_CONFIG_DIR": str(home), "CALLER_ONLY": _SECRET},
            "cwd": str(project),
            "stdin": json.dumps(event),
            **over,
        }
        return foreign_hook.foreign_hook(request)

    return type("Box", (), {
        "home": home, "project": project, "server": server, "calls": calls, "answers": answers,
        "plugin": staticmethod(plugin), "ask": staticmethod(ask),
    })


def test_a_done_script_is_answered_raw_and_gets_the_callers_environment(box):
    root = box.plugin()
    reply = box.ask(root / "scripts" / "h.py")
    assert reply == {"state": "done", "exit_code": 2, "stdout": "out", "stderr": "no"}
    _, interpreter, script, args, event, env, cwd, timeout, ticket = box.calls[0]
    assert (interpreter, args, timeout, ticket) == (None, (), 7, "a" * 32)
    assert Path(script).resolve() == (root / "scripts" / "h.py").resolve()
    assert env["CALLER_ONLY"] == _SECRET
    assert Path(env["CLAUDE_PLUGIN_ROOT"]).resolve() == root.resolve()
    assert json.loads(event)["tool_name"] == "Bash"
    assert cwd == str(box.project)


def test_a_second_ask_of_a_ticket_never_submits_again(box):
    script = box.plugin() / "scripts" / "h.py"
    box.answers["submit"] = foreign_hook_host.Answer("running")
    assert box.ask(script)["state"] == "running"
    assert box.ask(script)["state"] == "running"
    assert len(box.calls) == 1


def test_a_not_started_ticket_stays_not_started(box):
    script = box.plugin() / "scripts" / "h.py"
    box.answers["submit"] = foreign_hook_host.Answer("not_started", stderr=b"no answer: host cap")
    assert box.ask(script)["state"] == "not_started"
    assert box.ask(script)["state"] == "not_started"
    assert len(box.calls) == 1


def test_an_unregistered_script_is_left_to_the_door(box):
    box.plugin()
    stray = _write(box.project / "stray.py", "raise SystemExit(2)")
    assert box.ask(stray)["state"] == "not_started"
    assert box.calls == []


def test_a_removed_registration_answers_one_message_and_starts_nothing(box):
    root = box.plugin()
    box.ask(root / "scripts" / "h.py")
    _write(root / "hooks" / "hooks.json", {"hooks": {}})
    reply = box.ask(root / "scripts" / "h.py", ticket="b" * 32)
    assert reply["state"] == "done" and reply["exit_code"] == 0
    assert "h.py" in json.loads(reply["stdout"])["systemMessage"]
    assert len(box.calls) == 1


@pytest.mark.parametrize("after_claim", [False, True])
def test_a_failure_never_quotes_the_environment(box, monkeypatch, capsys, after_claim):
    script = box.plugin() / "scripts" / "h.py"

    def fail(*args, **kwargs):
        raise RuntimeError(_SECRET)

    if after_claim:
        monkeypatch.setattr(foreign_hook_host, "submit", fail)
    else:
        monkeypatch.setattr(hook_registrations, "lookup", fail)
    reply = box.ask(script)
    assert reply["state"] == ("lost" if after_claim else "not_started")
    assert _SECRET not in json.dumps(reply) + "".join(capsys.readouterr())
    if box.server.exists():
        assert all(_SECRET not in p.read_text(encoding="utf-8") for p in box.server.rglob("*") if p.is_file())


def test_outside_a_warm_engine_nothing_is_submitted(box, monkeypatch):
    script = box.plugin() / "scripts" / "h.py"
    monkeypatch.setattr(foreign_hook_host, "_in_warm_engine", lambda: False)
    assert box.ask(script)["state"] == "not_started"
    assert box.calls == []


def test_the_server_refuses_to_relay_hook_run_for_this_op_only():
    def params(op, entrypoint="hook-run"):
        return {"entrypoint": entrypoint, "argv": ["--stdin-hook", op, "s.py"]}

    assert server._is_relayed_foreign_hook("invoke.from_argv", params("hooks.foreign_hook"))
    assert not server._is_relayed_foreign_hook("invoke.from_argv", params("hooks.em_engine_nag"))
    assert not server._is_relayed_foreign_hook("invoke.from_argv", params("hooks.foreign_hook", "other"))
    assert not server._is_relayed_foreign_hook("hooks.foreign_hook", {})


def test_prompt_after_an_idle_exit_brings_the_host_back_before_the_next_call(box, monkeypatch):
    root = box.plugin()
    running: set = set()
    starts: list = []

    def start_host(wanted, interpreter, env, scripts):
        if wanted in running:
            return False
        running.add(wanted)
        starts.append(wanted)
        return True

    monkeypatch.setattr(foreign_hook_host, "start_host", start_host)
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(box.project),
        "env": {"CLAUDE_CONFIG_DIR": str(box.home)},
    }
    assert foreign_hook.warm_hosts(prompt) == {}
    foreign_hook.warm_hosts(prompt)
    assert len(starts) == 1
    running.clear()
    foreign_hook.warm_hosts(prompt)
    assert [Path(r).resolve() for r in starts] == [root.resolve()] * 2
    for event in ("SessionStart", "UserPromptSubmit"):
        assert foreign_hook.WARM_OP_NAME in event_dispatch.ops_for(event, "startup" if event == "SessionStart" else "")
