
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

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


def _pretooluse(command, **more):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": "/", "tool_input": {"command": command}, **more}


_DELETES = [("rm -rf /", True), ("ls -la", False), ("rm -rf build", False)]


@pytest.mark.parametrize("command,refused", _DELETES)
def test_engine_down_still_refuses_a_protected_delete(hook_run, monkeypatch, settings_home, command, refused):
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    code, body = _run(hook_run, monkeypatch, _pretooluse(command))

    hso = body["hookSpecificOutput"]
    assert code == 0
    if refused:
        assert hso["permissionDecision"] == "deny"
        assert "BLOCKED: recursive delete of" in hso["permissionDecisionReason"]
    else:
        assert "permissionDecision" not in hso and "guard did not run" in body["systemMessage"]


def test_engine_down_honours_the_delete_override_and_other_events(hook_run, monkeypatch, settings_home):
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    for event in (_pretooluse("rm -rf /", env={"COORDINATOR_ALLOW_RM": "1"}),
                  {**_pretooluse("rm -rf /"), "hook_event_name": "PostToolUse"}):
        _, body = _run(hook_run, monkeypatch, event)
        assert "deny" not in json.dumps(body) and "guard did not run" in body["systemMessage"]


@pytest.mark.parametrize("command,refused", _DELETES)
def test_a_failed_dispatch_still_refuses_a_protected_delete(hook_run, monkeypatch, settings_home, command, refused):
    import cc_invoke
    from coordinator_core import ipc

    def _no_op(*_args, **_named):
        raise ipc.HookDispatchError("hooks.x", -32601, "no such op")

    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: None)
    monkeypatch.setattr(ipc, "dispatch_from_hook", _no_op)
    code, body = _run(hook_run, monkeypatch, _pretooluse(command))

    assert code == 0
    assert (body["hookSpecificOutput"].get("permissionDecision") == "deny") is refused


@pytest.mark.parametrize("command,refused", _DELETES)
def test_any_error_in_the_dispatch_still_refuses_a_protected_delete(
    hook_run, monkeypatch, settings_home, capsys, command, refused
):
    import cc_invoke
    from coordinator_core import ipc

    def _broken(*_args, **_named):
        raise SyntaxError("half-written op module")

    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: None)
    monkeypatch.setattr(ipc, "dispatch_from_hook", _broken)
    code, body = _run(hook_run, monkeypatch, _pretooluse(command))

    assert code == 0
    assert (body["hookSpecificOutput"].get("permissionDecision") == "deny") is refused
    assert "SyntaxError: half-written op module" in capsys.readouterr().err


@pytest.mark.parametrize("stop", [SystemExit, KeyboardInterrupt])
@pytest.mark.parametrize("where", ["load", "dispatch"])
def test_an_exit_or_interrupt_is_not_swallowed(hook_run, monkeypatch, settings_home, stop, where):
    import cc_invoke
    from coordinator_core import ipc

    def _stopped(*_args, **_named):
        raise stop()

    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", _stopped if where == "load" else lambda: None)
    monkeypatch.setattr(ipc, "dispatch_from_hook", _stopped)
    with pytest.raises(stop):
        _run(hook_run, monkeypatch, _pretooluse("ls -la"))


@pytest.mark.parametrize("command,refused", _DELETES)
def test_outside_any_git_tree_a_protected_delete_is_still_refused(
    hook_run, monkeypatch, settings_home, command, refused
):
    import cc_invoke
    from coordinator_core.git import repo_root

    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.setattr(cc_invoke, "require_dispatch_engine_on_path", lambda: None)
    monkeypatch.setattr(repo_root, "show_toplevel", lambda _cwd=None: None)
    code, body = _run(hook_run, monkeypatch, _pretooluse(command))

    assert code == 0
    if refused:
        assert body["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        assert body == {}


def test_check_all_reads_its_names_as_utf8(hook_run, monkeypatch):
    raw = "hooks.\u201d\r\nhooks.b\n".encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    assert hook_run._read_check_all_names([]) == (["hooks.\u201d", "hooks.b"], 0)


def _tree(tmp_path, judge=True):
    """`hook-run.py` beside a `coordinator_core` that holds the judge alone, or not even that."""
    script = tmp_path / "coordinator" / "bin" / "hook-run.py"
    script.parent.mkdir(parents=True)
    script.write_bytes((_BIN / "hook-run.py").read_bytes())
    if judge:
        (tmp_path / "coordinator_core").mkdir()
        source = _BIN.parents[1] / "coordinator_core" / "protected_rm_target.py"
        (tmp_path / "coordinator_core" / source.name).write_bytes(source.read_bytes())
    return script


def _ask(script, raw, **more):
    """The answer of a real process to the raw event bytes, with Python's own choice of text encoding."""
    unset = ("PYTHONPATH", "COORDINATOR_ALLOW_RM", "PYTHONUTF8", "PYTHONIOENCODING")
    env = {k: v for k, v in os.environ.items() if k not in unset}
    env["COORDINATOR_SETTINGS_HOME"] = str(script.parents[2] / "settings")
    env.update(more)
    done = subprocess.run([sys.executable, str(script), "hooks.preuse_bash_dispatch"], env=env,
                          cwd=str(script.parents[2]), input=raw, capture_output=True, timeout=60,
                          **no_console_creationflags())
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout), done.stderr.decode("utf-8", "replace")


def _is_deny(body):
    return body["hookSpecificOutput"].get("permissionDecision") == "deny"


@pytest.mark.spawns_process
@pytest.mark.parametrize("judge", [True, False])
def test_a_tree_whose_engine_cannot_be_imported(tmp_path, judge):
    script = _tree(tmp_path, judge)
    for command, refused in _DELETES:
        body, _ = _ask(script, json.dumps(_pretooluse(command)).encode())
        assert _is_deny(body) is (refused and judge), (command, body)


# cp1252 stands for a Windows box without PYTHONUTF8; the empty set is whatever this box does by itself.
_STDIN = [pytest.param({"PYTHONIOENCODING": "cp1252"}, id="cp1252"), pytest.param({}, id="box-default")]


@pytest.mark.spawns_process
@pytest.mark.parametrize("env", _STDIN)
def test_the_event_is_utf8_whatever_the_locale(tmp_path, env):
    script = _tree(tmp_path)
    home = tmp_path / "Jos\u00e9"
    home.mkdir()
    env = {**env, "HOME": str(home), "USERPROFILE": str(home)}
    for command, refused in (
        ("rm -rf / # \u201d", True),
        ('rm -rf "%s"' % home.as_posix(), True),
        ('rm -rf "%s/build"' % home.as_posix(), False),
        ("ls # \u201d", False),
    ):
        body, _ = _ask(script, json.dumps(_pretooluse(command), ensure_ascii=False).encode("utf-8"), **env)
        assert _is_deny(body) is refused, (command, body)


@pytest.mark.spawns_process
@pytest.mark.parametrize("env", _STDIN)
def test_bytes_that_are_not_utf8_never_hide_a_protected_delete(tmp_path, env):
    script = _tree(tmp_path)
    for command, refused in (("rm -rf / # @", True), ("rm -rf @ /", True), ("ls @", False)):
        for junk in (b"\x9d", b"\xff\xfe", b"\xe2\x80"):
            raw = json.dumps(_pretooluse(command)).encode().replace(b"@", junk)
            body, _ = _ask(script, raw, **env)
            assert _is_deny(body) is refused, (command, junk, body)


@pytest.mark.spawns_process
def test_a_half_written_engine_still_refuses_a_protected_delete(tmp_path):
    script = _tree(tmp_path)
    (script.parent / "lib").mkdir()
    (script.parent / "lib" / "__init__.py").write_bytes(b"def half(\n")
    for command, refused in _DELETES:
        body, err = _ask(script, json.dumps(_pretooluse(command)).encode())
        assert _is_deny(body) is refused, (command, body)
        assert "engine unreachable (SyntaxError: " in err
    log = (tmp_path / "settings" / "state" / "door-fail-open.log").read_text(encoding="utf-8")
    assert "class=broken" in log and "detail=SyntaxError: " in log


@pytest.mark.spawns_process
@pytest.mark.parametrize("broken", [None, "coordinator_core/__init__.py", "coordinator_core/bash_guards/__init__.py"])
def test_a_broken_engine_costs_no_target_of_a_command_its_verdict(tmp_path, broken):
    script = _tree(tmp_path)
    if broken:
        (tmp_path / broken).parent.mkdir(exist_ok=True)
        (tmp_path / broken).write_bytes(b"def half(\n")
    for command, refused in (("rm -rf build /", True), ("rm -rf build other", False)):
        body, _ = _ask(script, json.dumps(_pretooluse(command)).encode(), PYTHONPATH=str(tmp_path))
        assert _is_deny(body) is refused, (command, body)


@pytest.mark.spawns_process
def test_a_delete_over_ssh_is_refused_from_the_file_beside_the_judge(tmp_path):
    script = _tree(tmp_path)
    away = _pretooluse("ssh box 'rm -rf /'")
    assert not _is_deny(_ask(script, json.dumps(away).encode())[0])
    source = _BIN.parents[1] / "coordinator_core" / "remote_rm_target.py"
    (tmp_path / "coordinator_core" / source.name).write_bytes(source.read_bytes())
    for command, refused in (("ssh box 'rm -rf /'", True), ("ssh box 'rm -rf ~/builds/x'", False), ("rm -rf /", True)):
        body, _ = _ask(script, json.dumps(_pretooluse(command)).encode())
        assert _is_deny(body) is refused, (command, body)


_RAISES = b"raise RuntimeError('half-written')\n"
_OTHER_JUDGE = b"import sys, types\nname = __name__ + '.protected_rm_target'\nsys.modules[name] = types.ModuleType(name)\n"
_UNLOADABLE = [
    pytest.param("__init__.py", _RAISES, id="engine-raises"),
    pytest.param("__init__.py", _OTHER_JUDGE, id="engine-holds-another-judge"),
    pytest.param("_rm_indirect.py", _RAISES, id="bindings-raise"),
    pytest.param("_rm_indirect.py", None, id="bindings-missing"),
]


@pytest.mark.spawns_process
@pytest.mark.parametrize("name,text", _UNLOADABLE)
def test_an_engine_that_cannot_be_loaded_refuses_every_form_of_a_protected_delete(tmp_path, name, text):
    """Without the file that reads variables, a delete through one is refused like one whose variable has no value."""
    script = _tree(tmp_path)
    engine = tmp_path / "coordinator_core"
    for sibling in ("_rm_indirect.py", "remote_rm_target.py"):
        (engine / sibling).write_bytes((_BIN.parents[1] / "coordinator_core" / sibling).read_bytes())
    (engine / "__init__.py").write_bytes(b"")
    (engine / name).unlink()
    if text is not None:
        (engine / name).write_bytes(text)
    home = tmp_path / "home"
    home.mkdir()
    env = {"PYTHONPATH": str(tmp_path), "HOME": str(home), "USERPROFILE": str(home)}
    commands = [
        ("rm -rf /", True),
        ("rm -rf / 2>&1 | tee $LOG", True),
        ('rm -rf "%s"' % home.as_posix(), True),
        ('rm -rf "$HOME"', True),
        ("rm -rf $HOME/*", True),
        ("cd $HOME && rm -rf .", True),
        ("D=/; cd $D && rm -rf *", True),
        ('D=/; rm -rf "$D"', True),
        ("""bash -c 'D=/; rm -rf "$D"'""", True),
        ("echo / | xargs rm -rf", True),
        ("ssh box 'rm -rf /'", True),
        ("rm -rf build", False),
        ("cd $HOME && rm -rf build", False),
        ('rm -rf "$HOME/build" | tee $LOG', False),
        ("rm -rf '$D'", False),
        ("ssh box 'rm -rf ~/builds/x'", False),
        ('D=build; rm -rf "$D"', name == "_rm_indirect.py"),
    ]
    for command, refused in commands:
        body, _ = _ask(script, json.dumps(_pretooluse(command)).encode(), **env)
        assert _is_deny(body) is refused, (command, body)
        assert refused or "guard did not run" in body["systemMessage"], (command, body)
