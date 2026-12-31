"""A shell command whose guards run past the hook deadline, or crash, is never allowed in silence: one that destroys
what cannot be got back is refused, any other is allowed with a visible notice, and either leaves a line in the
fail-open log.

Commands are question text; nothing runs them.
"""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from coordinator_core import _settings_home
from coordinator_core.bash_guards import dispatch
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.hooks import preuse_bash_dispatch as pbd
from coordinator_core.telemetry import op_latency
from coordinator_core.warm import hook_http, residency, server
from coordinator_core.win_portability import no_console_creationflags

_REFUSED = [
    ("Bash", "rm -rf /"), ("Bash", "rm -rf /*"), ("Bash", "sudo rm -rf /"),
    ("Bash", "git reset --hard"), ("Bash", "cd sub && git -C x reset --hard HEAD~1"), ("Bash", "git clean -fd"),
    ("Bash", "bash -c 'git clean -xdf'"), ("PowerShell", "git reset --hard"), ("PowerShell", "git clean -fd"),
    ("PowerShell", "Remove-Item -Recurse -Force C:\\"), ("PowerShell", "Remove-Item $HOME -Recurse -Force"),
    ("Bash", "git push origin main"), ("Bash", "git branch -D topic"), ("Bash", "git stash drop"),
]
_ALLOWED = [
    ("Bash", "ls"), ("Bash", "git status"), ("Bash", "rm notes.txt"), ("Bash", "rm -rf build"),
    ("Bash", "rm -rf ./build/out"), ("PowerShell", "Get-ChildItem"), ("PowerShell", "Remove-Item notes.txt"),
    ("PowerShell", "Remove-Item -Recurse -Force build"), ("Bash", "git clean -nfd"), ("Bash", "git reset --soft HEAD~1"),
    ("Bash", 'git commit -m "no git reset --hard; no git push"'), ("Bash", "echo git clean -fd"),
]


_SHELL_OP = "hooks.preuse_bash_dispatch"


@pytest.fixture
def log(monkeypatch, tmp_path):
    """The fail-open log's lines, once one was written or two seconds went by."""
    home = tmp_path / "settings"
    monkeypatch.setattr(_settings_home, "settings_home", lambda: home)
    path = home / "state" / hook_http.FAILURE_LOG_NAME

    def lines(wait=2.0):
        end = time.monotonic() + wait
        while not path.exists() and time.monotonic() < end:
            time.sleep(0.02)
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    return lines


@pytest.fixture
def running_out(monkeypatch):
    """Call the result from the stalled part: the frame's time ends just after that part began, however busy the box."""
    began = threading.Event()

    def left():
        if threading.current_thread() is not threading.main_thread():
            return 30.0  # a frame inside the frame under test
        assert began.wait(20.0), "the part that runs late never began"
        return 0.05

    monkeypatch.setattr(pp, "_wait_budget_s", left)
    return began.set


@pytest.fixture
def engine(monkeypatch):
    """This process answers for the engine, as its server does."""
    monkeypatch.setattr(residency, "_serving", True, raising=False)


@pytest.fixture(params=["guards", "before-them"])
def late(request, engine, running_out, monkeypatch):
    """The engine's guards, or something ahead of them, start in time and outlast the deadline."""
    release = threading.Event()

    def outlast(*_a, **_k):
        running_out()
        release.wait(20.0)

    if request.param == "guards":
        monkeypatch.setattr(dispatch, "evaluate_payload_json", outlast)
    else:
        monkeypatch.setattr(ed, "_chain", outlast)
    yield
    release.set()


@pytest.fixture
def stalled_chain(running_out, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(ed, "_chain", lambda _event, *_mail: running_out() or release.wait(20.0) and {})
    yield
    release.set()


@pytest.fixture(params=["raises", "not-registered"])
def crashed(request, monkeypatch):
    """The shell op itself breaks, outside the part that answers for a broken chain."""
    if request.param == "raises":
        def broken(_params):
            raise ValueError("broken")

        monkeypatch.setattr(pbd, "_timed_chain", broken)
    else:
        real = ed._call_op
        monkeypatch.setattr(ed, "_call_op", lambda op, event: None if op == _SHELL_OP else real(op, event))


@pytest.fixture
def no_dispatcher(monkeypatch):
    """`preuse_bash_dispatch` does not import, so its op answers nothing either."""
    real = ed._call_op
    monkeypatch.setattr(ed, "_call_op", lambda op, event: None if op == _SHELL_OP else real(op, event))
    monkeypatch.setitem(sys.modules, "coordinator_core.hooks.preuse_bash_dispatch", None)
    monkeypatch.delattr("coordinator_core.hooks.preuse_bash_dispatch")


def _event(tool, command, cwd, **more):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command},
            "session_id": "late", "cwd": str(cwd), "env": {}, **more}


def _denied(out):
    return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _told(out):
    said = out.get("hookSpecificOutput", {}).get("additionalContext", "")
    return not _denied(out) and "not evaluated" in out.get("systemMessage", "") and "not evaluated" in said


@pytest.mark.parametrize("tool, command", _REFUSED)
def test_late_guards_refuse_what_cannot_be_got_back(late, log, tmp_path, tool, command):
    out = ed.dispatch_event(_event(tool, command, tmp_path))
    assert _denied(out) and out["hookSpecificOutput"]["permissionDecisionReason"], out
    assert log() and all("refused" in line for line in log()), log()


@pytest.mark.parametrize("tool, command", _ALLOWED)
def test_late_guards_allow_the_rest_and_say_so(late, log, tmp_path, tool, command):
    out = ed.dispatch_event(_event(tool, command, tmp_path))
    assert _told(out), out
    assert log() and all("allowed, not evaluated" in line and "session=late" in line for line in log()), log()


@pytest.mark.parametrize("tool, form, runs", [
    *((("PowerShell", form, True)) for form in (
        "if ($true) { %s }", "if($true){%s}", "if ($a) { 1 } else { %s }", "foreach ($b in 1,2) { %s }", "1 | % { %s }",
        "1 | ForEach-Object { %s }", "try { %s } catch { 1 }", "switch (1) { 1 { %s } }", "function f { %s }",
        "$x = { %s }", "$r = %s", "$r=%s", "if ($a) { $r = %s }", "# it's\nif ($a) { %s }", "Write-Output `{ ; & { %s }",
    )),
    *((("Bash", form, True)) for form in (
        "f() { %s; }; f", "function f { %s; }", "case a in a) %s;; esac", "if a; then b; elif %s; then c; fi",
        "until %s; do x; done",
    )),
    *((("PowerShell", form, False)) for form in (
        "Write-Output '{ %s }'", 'Write-Output "if ($a) { %s }"', "$x = '%s'", "$x = @{ text = '%s' }", "# { %s }",
        "git commit -m 'x { %s }'",
    )),
    *((("Bash", form, False)) for form in ("echo '{ %s; }'", 'git commit -m "f() { %s; }"', "echo %s", "# %s")),
])
def test_the_reader_finds_a_command_wherever_the_shell_runs_it(tool, form, runs):
    powershell = tool == "PowerShell"
    assert pbd._runs_irreversible(form.replace("%s", "git push origin main"), powershell) is runs
    assert pbd._runs_irreversible(form.replace("%s", "git branch -D x"), powershell) is runs
    assert pbd._unjudged_work_loss.form_of(form.replace("%s", "git reset --hard"), powershell) == ("git reset --hard" if runs else None)


def test_a_ref_in_braces_is_no_block():
    assert pbd._unjudged_work_loss.form_of("git reset HEAD@{1} --hard", True) == "git reset --hard"


@pytest.mark.parametrize("command, name", [
    ("git reset --hard", "COORDINATOR_ALLOW_ORPHAN"), ("git reset --hard", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    ("git clean -fd", "COORDINATOR_OVERRIDE_GIT_CLEAN"), ("rm -rf /", "COORDINATOR_ALLOW_RM"),
])
def test_an_override_still_counts(late, log, tmp_path, command, name):
    out = ed.dispatch_event(_event("Bash", command, tmp_path, env={name: "1"}))
    assert _told(out), out


def test_a_command_the_parser_breaks_on_is_told(late, log, tmp_path, monkeypatch):
    def broken(*_a):
        raise RecursionError

    monkeypatch.setattr(pbd, "_runs_irreversible", broken, raising=False)
    out = ed.dispatch_event(_event("Bash", "ls", tmp_path))
    assert _told(out) and log(), out
    assert _denied(ed.dispatch_event(_event("Bash", "rm -rf /", tmp_path)))


_COLD = [
    ("git reset --hard", False), ("git clean -fd", False), ("ls", False), ("rm -rf /", True), ("git push origin main", True),
]


@pytest.mark.parametrize("command, refused", _COLD)
@pytest.mark.parametrize("engine_comes_up", [False, True])
def test_late_guards_of_a_cold_run(monkeypatch, running_out, log, tmp_path, command, refused, engine_comes_up):
    """No engine was reached (APM ruling 2026-12-23, condition 1), also when one starts while the cold run judges."""
    release = threading.Event()
    monkeypatch.setattr(residency, "_resident", False)
    monkeypatch.setattr(residency, "_serving", False, raising=False)
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)

    def outlast(_event, *_mail):
        if engine_comes_up:
            monkeypatch.setenv(op_latency.ROUTE_ENV, op_latency.WARM_SERVER)
        running_out()
        release.wait(20.0)

    monkeypatch.setattr(ed, "_chain", outlast)
    out = ed.dispatch_event(_event("Bash", command, tmp_path))
    release.set()
    assert _denied(out) if refused else _told(out), out
    assert log(), "no line in the fail-open log"


_CHILD = """
import json, sys, threading
from coordinator_core.hooks import _preuse_phases as pp, event_dispatch as ed
from coordinator_core.telemetry import op_latency
pp._door_deadline_s = lambda: 0.3
ed._chain = lambda _event: threading.Event().wait(20.0)
answers = [ed.dispatch_event(event) for event in json.load(sys.stdin)]
print(json.dumps([op_latency.execution_route(), answers]))
"""


@pytest.mark.spawns_process
def test_a_child_that_inherits_the_engines_environment_is_a_cold_run(tmp_path):
    env = {**os.environ, op_latency.ROUTE_ENV: op_latency.WARM_SERVER, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"),
           "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    events = [_event("Bash", command, tmp_path) for command, _refused in _COLD]
    done = subprocess.run([sys.executable, "-c", _CHILD], input=json.dumps(events), capture_output=True, text=True,
                          env=env, timeout=60, **no_console_creationflags())
    assert done.returncode == 0, done.stderr[-2000:]
    route, answers = json.loads(done.stdout.splitlines()[-1])
    assert route == op_latency.WARM_SERVER
    for (command, refused), out in zip(_COLD, answers):
        assert _denied(out) if refused else _told(out), (command, out)


def test_the_server_and_its_workers_answer_for_the_engine(monkeypatch):
    monkeypatch.setattr(residency, "_resident", False)
    monkeypatch.setattr(residency, "_serving", False)
    assert not residency.answers_for_engine()
    residency.mark_resident()
    assert residency.answers_for_engine()
    monkeypatch.setattr(residency, "_resident", False)
    monkeypatch.setenv(op_latency.ROUTE_ENV, op_latency.IN_PROCESS)
    server._declare_execution_route()  # both servers call it at boot
    assert residency.answers_for_engine()


def test_an_unwritable_log_changes_no_answer(late, monkeypatch, tmp_path):
    def broken(*_a, **_k):
        raise OSError("no home")

    monkeypatch.setattr(hook_http, "record_failure", broken)
    assert _denied(ed.dispatch_event(_event("Bash", "rm -rf /", tmp_path)))
    assert _told(ed.dispatch_event(_event("Bash", "ls", tmp_path)))


def test_a_log_that_hangs_does_not_hold_the_answer(late, monkeypatch, tmp_path):
    release = threading.Event()
    monkeypatch.setattr(hook_http, "record_failure", lambda *_a, **_k: release.wait(20.0))
    began = time.monotonic()
    out = ed.dispatch_event(_event("Bash", "rm -rf /", tmp_path))
    took = time.monotonic() - began
    release.set()
    assert _denied(out) and took < 10.0


@pytest.mark.parametrize("command, refused", [
    ("rm -rf /", True), ("git push origin main", True), ("ls", False), ("rm -rf build", False),
    # APM ruling 2026-12-23: a crash would meet the retry as well, so these two pass with the notice.
    ("git reset --hard", False), ("git clean -fd", False),
])
def test_a_crashed_shell_op_is_no_verdict(crashed, log, tmp_path, command, refused):
    out = ed.dispatch_event(_event("Bash", command, tmp_path))
    assert _denied(out) if refused else _told(out), out
    assert log() and "crashed" in log()[0], log()


@pytest.mark.parametrize("command, refused", [("rm -rf /", True), ("git push origin main", True), ("ls", False)])
@pytest.mark.parametrize("in_time", [True, False])
def test_a_dispatcher_that_does_not_import_is_no_verdict(
    no_dispatcher, request, log, tmp_path, command, refused, in_time
):
    if not in_time:
        request.getfixturevalue("stalled_chain")
    out = ed.dispatch_event(_event("Bash", command, tmp_path))
    assert _denied(out) if refused else _told(out), out
    assert log() and "failed to import" in log()[0], log()


@pytest.mark.parametrize("command,refused", [("rm -rf /", True), ("ls", False)])
def test_a_verdict_does_not_wait_for_the_record_of_the_call(running_out, monkeypatch, log, tmp_path, command, refused):
    """The guards had judged; hashing a file the command reads ran late and cost the call its answer."""
    release = threading.Event()
    monkeypatch.setattr(dispatch, "_record_bash_write_claims", lambda *_a: running_out() or release.wait(20.0))
    out = ed.dispatch_event(_event("Bash", command, tmp_path))
    release.set()
    assert _denied(out) is refused, out
    assert "not evaluated" not in str(out) and log(0.2) == []


def test_a_judged_command_keeps_its_answer_when_a_later_op_is_late(running_out, monkeypatch, log, tmp_path):
    """What the guards said used to be lost with the frame; it is kept, and no missing verdict is claimed."""
    release = threading.Event()
    real = ed._call_op
    said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "from the guards"}}
    monkeypatch.setattr(dispatch, "evaluate_payload_json", lambda *_a, **_k: said)

    def call(op, event):
        if op == _SHELL_OP:
            return real(op, event)
        running_out()
        release.wait(20.0)
        return None

    monkeypatch.setattr(ed, "_call_op", call)
    out = ed.dispatch_event(_event("Bash", "git clean -fd", tmp_path))
    release.set()
    assert "from the guards" in out["hookSpecificOutput"]["additionalContext"], out
    assert "not evaluated" not in str(out) and log(0.2) == []


def test_only_a_shell_question_is_told(stalled_chain, log, tmp_path):
    after = ed.dispatch_event({**_event("Bash", "ls", tmp_path), "hook_event_name": "PostToolUse"})
    before = ed.dispatch_event(_event("Bash", "ls", tmp_path))
    assert after == {} and _told(before), (after, before)


def _late_guard(monkeypatch, name, running_out):
    """Guard `name` of the real chain runs until released."""
    import dataclasses

    release = threading.Event()
    real = dispatch._build_guard_chain
    monkeypatch.setattr(dispatch, "_build_guard_chain", lambda *a, **k: [
        dataclasses.replace(entry, fn=lambda: running_out() or release.wait(20.0) and None) if entry.name == name else entry
        for entry in real(*a, **k)])
    return release.set


def test_a_late_advisory_guard_costs_its_advice_not_the_verdict(running_out, monkeypatch, log, tmp_path):
    """The guards that can refuse had all passed when the live-run question took over a second."""
    release = _late_guard(monkeypatch, "block-em-post-fire-product-write", running_out)
    out = ed.dispatch_event(_event("Bash", "ls", tmp_path))
    release()
    assert not _denied(out) and "not evaluated" not in str(out) and log(0.2) == []


def test_a_late_refusing_guard_is_still_no_verdict(running_out, monkeypatch, log, tmp_path):
    release = _late_guard(monkeypatch, "destructive-rm", running_out)
    out = ed.dispatch_event(_event("Bash", "ls", tmp_path))
    release()
    assert _told(out), out


@pytest.mark.parametrize("command,last", [
    ("ls", "bump-foreign-repo-write"), ("git commit -m x", "validate-commit"), ("sed -i s/a/b/ x.py", "em-code-edit-pause"),
])
def test_the_verdict_stands_after_the_last_guard_that_can_refuse(tmp_path, command, last):
    from coordinator_core.deny_registry import GUARD_DENY_CLASS

    chain = dispatch._build_guard_chain(command, "s", str(tmp_path), _event("Bash", command, tmp_path), None, None, None)
    end = dispatch._refusers_end(chain, command)
    assert chain[end - 1].name == last
    after = {e.name for e in chain[end:] if e.fail_closed or e.name in GUARD_DENY_CLASS}
    assert after <= set(dispatch._refuses_only_with()), after
