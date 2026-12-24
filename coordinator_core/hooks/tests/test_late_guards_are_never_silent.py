"""A shell command whose guards run past the hook deadline, or crash, is never allowed in silence: one that destroys
what cannot be got back is refused, any other is allowed with a visible notice, and either leaves a line in the
fail-open log.

Commands are question text; nothing runs them.
"""

import sys
import threading
import time

import pytest

from coordinator_core import _settings_home, dispatch_abandon
from coordinator_core.bash_guards import dispatch
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.hooks import preuse_bash_dispatch as pbd
from coordinator_core.warm import hook_http

_REFUSED = [
    ("Bash", "rm -rf /"), ("Bash", "rm -rf /*"), ("Bash", "sudo rm -rf /"),
    ("Bash", "git reset --hard"), ("Bash", "cd sub && git -C x reset --hard HEAD~1"), ("Bash", "git clean -fd"),
    ("Bash", "bash -c 'git clean -xdf'"), ("PowerShell", "git reset --hard"), ("PowerShell", "git clean -fd"),
    ("PowerShell", "Remove-Item -Recurse -Force C:\\"), ("PowerShell", "Remove-Item C:\\Users -Recurse -Force"),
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
def short(monkeypatch):
    """1.5 s for the whole answer, all of it open to a new op: with the usual margin of 2 s none would start."""
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 1.5)
    monkeypatch.setattr(dispatch_abandon, "REPLY_MARGIN_SECS", 0.0)


@pytest.fixture(params=["guards", "before-them"])
def late(request, short, monkeypatch):
    """The guards, or something ahead of them, start in time and outlast the deadline."""
    started, release = threading.Event(), threading.Event()

    def outlast(*_a, **_k):
        started.set()
        release.wait(10.0)

    if request.param == "guards":
        monkeypatch.setattr(dispatch, "evaluate_payload_json", outlast)
    else:
        monkeypatch.setattr(ed, "_chain", outlast)
    yield
    release.set()
    assert started.is_set(), "nothing ran late: the deadline stopped the frame before it"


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


@pytest.mark.parametrize("command, name", [
    ("git reset --hard", "COORDINATOR_ALLOW_ORPHAN"), ("git reset --hard", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    ("git clean -fd", "COORDINATOR_OVERRIDE_GIT_CLEAN"), ("rm -rf /", "COORDINATOR_ALLOW_RM"),
])
def test_an_override_still_counts(late, log, tmp_path, command, name):
    out = ed.dispatch_event(_event("Bash", command, tmp_path, env={name: "1"}))
    assert _told(out), out


def test_a_command_the_parser_breaks_on_is_told(late, log, tmp_path):
    out = ed.dispatch_event(_event("Bash", "eval " * 4000 + "ls", tmp_path))
    assert _told(out) and log(), out


def test_an_unwritable_log_changes_no_answer(late, monkeypatch, tmp_path):
    def broken():
        raise OSError("no home")

    monkeypatch.setattr(_settings_home, "settings_home", broken)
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
    no_dispatcher, short, log, tmp_path, monkeypatch, command, refused, in_time
):
    release = threading.Event()
    if not in_time:
        monkeypatch.setattr(ed, "_chain", lambda _event: release.wait(10.0) and {})
    out = ed.dispatch_event(_event("Bash", command, tmp_path))
    release.set()
    assert _denied(out) if refused else _told(out), out
    assert log() and "failed to import" in log()[0], log()


def test_a_judged_command_keeps_its_answer_when_a_later_op_is_late(short, monkeypatch, log, tmp_path):
    """What the guards said used to be lost with the frame; it is kept, and no missing verdict is claimed."""
    release, later = threading.Event(), threading.Event()
    real = ed._call_op
    said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "from the guards"}}
    monkeypatch.setattr(dispatch, "evaluate_payload_json", lambda *_a, **_k: said)
    monkeypatch.setattr(pbd, "_prefire_deny", lambda _params: None)

    def call(op, event):
        if op == _SHELL_OP:
            return real(op, event)
        later.set()
        release.wait(10.0)
        return None

    monkeypatch.setattr(ed, "_call_op", call)
    out = ed.dispatch_event(_event("Bash", "git clean -fd", tmp_path))
    release.set()
    assert later.is_set() and "from the guards" in out["hookSpecificOutput"]["additionalContext"], out
    assert "not evaluated" not in str(out) and log(0.2) == []


def test_only_a_shell_question_is_told(short, monkeypatch, log, tmp_path):
    release = threading.Event()
    monkeypatch.setattr(ed, "_chain", lambda _event: release.wait(10.0) and {})
    after = ed.dispatch_event({**_event("Bash", "ls", tmp_path), "hook_event_name": "PostToolUse"})
    before = ed.dispatch_event(_event("Bash", "ls", tmp_path))
    release.set()
    assert after == {} and _told(before), (after, before)
