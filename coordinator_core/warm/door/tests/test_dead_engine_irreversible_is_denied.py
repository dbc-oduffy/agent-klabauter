"""With no engine verdict, an irreversible-shaped command is denied naming the command; a recoverable one passes."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.warm import hook_http
from coordinator_core.warm.door.tests.test_cold_leg_kill_telemetry import (  # noqa: F401 -- fixtures
    _HANG,
    _Harness,
    door,
)
from coordinator_core.warm.door.tests.test_protected_delete_native_verdict import _error
from coordinator_core.warm.door.tests.test_work_loss_without_verdict import (
    _ALLOWS,
    _CRASH,
    _OUT_OF_TIME,
    _RAN_OUT,
    _DENIES,
    _reason,
    ask,  # noqa: F401 -- fixture
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_PUSH = "git push --force origin main"


@pytest.fixture
def dead_engine(door, tmp_path, monkeypatch):
    harness = _Harness(door, tmp_path, _HANG, monkeypatch)
    yield harness
    harness.close()


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_an_unrun_irreversible_command_is_denied_naming_the_command_and_logged_once(dead_engine, tool):
    proc = dead_engine.hook(_PUSH, tool)
    assert proc.returncode == 0, proc.stderr
    body = json.loads(proc.stdout.decode("utf-8", "replace"))["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    assert "DENIED" in body["permissionDecisionReason"]
    assert _PUSH in body["permissionDecisionReason"]
    assert "cold guard gave no verdict" in body["permissionDecisionReason"]
    rows = dead_engine.rows()
    assert len(rows) == 1, rows
    assert rows[0]["cause"].endswith("irreversible_shaped=true")


def test_a_native_exact_row_still_denies_with_no_row(dead_engine):
    out = dead_engine.hook("git worktree add ../x").stdout.decode("utf-8", "replace")
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "BLOCKED by block-worktree-creation" in out
    assert dead_engine.rows() == []


def test_a_command_that_is_not_irreversible_shaped_is_not_denied(dead_engine):
    out = dead_engine.hook("echo hi").stdout.decode("utf-8", "replace")
    assert "DENIED" not in out
    assert '"deny"' not in out


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("op", ["hooks.dispatch_event", "hooks.preuse_bash_dispatch"])
def test_worker_lost_and_cold_judge_failed(ask, tool, op):
    """A worker that dies before a replacement answers leaves the final decision to the launcher."""
    from coordinator_core.warm.server import _ask_cold

    reply = _ask_cold({"id": 1, "method": "invoke.from_argv"}, "the worker died answering it", None)
    wire = (json.dumps(reply) + "\n").encode()
    for cmd in ("git branch -D topic", "git stash drop", _PUSH):
        reason = _reason(ask(wire, _CRASH, cmd, tool, op))
        assert reason and "DENIED" in reason and cmd in reason
        assert "allowed UNCHECKED" not in ask.stderr
    ordinary = json.loads(ask(wire, _CRASH, "git status", tool, op))
    assert ordinary.get("systemMessage") and not ordinary["hookSpecificOutput"].get("permissionDecision")


@pytest.mark.parametrize("script", [None, _CRASH, "", "print('  ')", "print('{}')\nraise SystemExit(1)"],
                         ids=["no-entrypoint", "crash", "silent", "whitespace", "failed-with-output"])
def test_absent_or_unanswered_cold_guard(ask, script):
    reason = _reason(ask("absent", script, _PUSH))
    assert reason and _PUSH in reason and "DENIED" in reason
    assert "door-fail-open.log" in reason and "Group EM" in reason
    assert "retry once" not in reason and "COORDINATOR_ALLOW_UNJUDGED" not in reason
    assert ask.log.count("class=irreversible") == 1
    assert "allowed UNCHECKED" not in ask.stderr
    other = json.loads(ask("absent", script, "git status"))
    assert other.get("systemMessage") and not other["hookSpecificOutput"].get("permissionDecision")


@pytest.mark.parametrize("command", [
    "git push origin topic", "git branch -D topic", "git stash drop", "git stash clear",
    "p4 submit", "p4 shelve", "gh pr merge 7", "gh release create v1",
])
def test_cold_failure_checks_the_existing_timeout_list(ask, command):
    for script in (_CRASH, "", None):
        assert "DENIED" in (_reason(ask("absent", script, command)) or "")


@pytest.mark.parametrize("tool,command", [
    ("Bash", "git branch -d topic"), ("Bash", "git stash show"), ("Bash", "echo 'git push origin topic'"),
    ("PowerShell", "git status"), ("Read", _PUSH), ("Bash", "git commit"),
    ("Bash", 'git commit -m "git push later"'),
])
def test_other_commands_keep_the_note_after_cold_failure(ask, tool, command):
    body = json.loads(ask("absent", _CRASH, command, tool))
    assert body.get("systemMessage") and not body["hookSpecificOutput"].get("permissionDecision")


def test_a_working_cold_judge_supplies_the_answer(ask):
    assert json.loads(ask("absent", _ALLOWS, _PUSH)) == {}
    assert _reason(ask("absent", _DENIES, _PUSH)) == "judged cold"
    assert _reason(ask("absent", _CRASH, _PUSH, hook_event_name="PostToolUse")) is None


def test_unstartable_cold_guard(ask, monkeypatch, tmp_path):
    setup = {"engine_ref": "bad-python"} if os.name == "nt" else {}
    if os.name != "nt":
        monkeypatch.setenv("PATH", str(tmp_path))
    reason = _reason(ask("absent", _ALLOWS, _PUSH, **setup))
    assert reason and "could not be started" in reason and _PUSH in reason
    assert "setup.py" not in reason and "door-fail-open.log" in reason
    assert json.loads(ask("absent", _DENIES, "git status", **setup))["systemMessage"]


@pytest.mark.parametrize("source", ["none", "env", "sidecar", "pointer", "unstamped"])
def test_absent_and_broken_installations_are_distinct(ask, source):
    body = ask("absent", None, _PUSH, engine_ref=source)
    if source == "none":
        assert _reason(body) is None
        assert "Reinstall" in json.loads(body)["systemMessage"]
    else:
        assert _PUSH in _reason(body) and "Group EM" in _reason(body)
        assert "door-fail-open.log" in _reason(body)
        assert "COORDINATOR_ALLOW_UNJUDGED" not in body


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("place", ["payload", "environment"])
def test_only_broken_helpers_honour_the_group_em_exception(ask, monkeypatch, tool, place):
    key = "COORDINATOR_ALLOW_UNJUDGED"
    extra = {"env": {key: "1"}} if place == "payload" else {}
    if place == "environment":
        monkeypatch.setenv(key, "1")
    for script in (_CRASH, None, "print('{\"systemMessage\":\"coordinator: the shell guards crashed\"}')"):
        body = ask("absent", script, _PUSH, tool, **extra)
        assert _reason(body) is None and json.loads(body)["systemMessage"]
        assert ask.log.count(key) == 1
    assert _reason(ask("absent", _DENIES, _PUSH, tool, **extra)) == "judged cold"
    assert _reason(ask("absent", _RAN_OUT, _PUSH, tool, **extra))
    assert _reason(ask(_OUT_OF_TIME, _CRASH, _PUSH, tool, **extra))
    assert key not in ask.log
    assert _reason(ask("absent", _CRASH, "rm -rf /", tool, **extra))
    assert key not in ask.log


def test_call_environment_wins_and_ordinary_commands_never_use_the_exception(ask, monkeypatch):
    key = "COORDINATOR_ALLOW_UNJUDGED"
    monkeypatch.setenv(key, "1")
    for env in ({}, {key: "0"}, {key: "yes"}):
        assert _reason(ask("absent", _CRASH, _PUSH, env=env))
        assert key not in ask.log
    assert _reason(ask("absent", _CRASH, "git status")) is None
    assert key not in ask.log


@pytest.mark.parametrize("script", [_CRASH, _HANG], ids=["broken", "late"])
def test_an_advisory_hook_never_blocks_the_working_judges_allow(ask, script):
    assert json.loads(ask("absent", _ALLOWS, _PUSH)) == {}
    assert ask("absent", script, _PUSH, args=("--advisory",)) == ""
    assert ask("absent", _CRASH, "git status", args=("--advisory",)) == ""
    assert not _reason(ask(_OUT_OF_TIME, _CRASH, _PUSH, args=("--advisory",)) or "{}")


@pytest.mark.parametrize("op", ["hooks.dispatch_event", "hooks.preuse_bash_dispatch"])
@pytest.mark.parametrize("answer", [{}, None, {"hookSpecificOutput": {"permissionDecision": "allow"}}])
def test_a_healthy_shell_allow_is_never_silent(ask, monkeypatch, capsys, op, answer):
    import runpy
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from coordinator_core import ipc

    script = Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "hook-run.py"
    main = runpy.run_path(str(script))["main"]
    event = {"tool_name": "Bash", "hook_event_name": "PreToolUse", "tool_input": {"command": _PUSH}}
    seen = []
    monkeypatch.setitem(sys.modules, "lib", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "cc_invoke", SimpleNamespace(require_dispatch_engine_on_path=lambda: None))
    monkeypatch.setitem(main.__globals__, "_read_stdin", lambda: json.dumps(event))
    monkeypatch.setitem(main.__globals__, "_ask_for_the_engine_back", lambda: None)
    monkeypatch.setattr(ipc, "dispatch_from_hook", lambda name, *a, **kw: seen.append(name) or answer)
    assert main(["hook-run", op]) == 0
    assert seen == [op]
    raw = capsys.readouterr().out
    assert raw.strip() and json.loads(raw) == answer
    assert ask("absent", f"print({raw!r}, end='')", _PUSH, op=op).strip() == raw.strip()


@pytest.mark.parametrize("named_first", [True, False])
@pytest.mark.parametrize("failure", ["missing-script", "bad-python", "crash"])
def test_serve_judges_each_call_with_its_own_installation(door, tmp_path, monkeypatch, named_first, failure):
    import shutil

    from coordinator_core.warm.door.tests.test_hook_run_serve import _one_shot, _payload, _rig, _serving

    rig = _rig(door, tmp_path)
    try:
        env = rig.env()
        named = {"COORDINATOR_DOOR_ENGINE_ROOT": env.pop("COORDINATOR_DOOR_ENGINE_ROOT")}
        env["COORDINATOR_WARM_LISTENER_AUTOSTART"] = "0"
        monkeypatch.setattr(rig, "env", lambda: env)
        script = rig.root / "coordinator" / "bin" / "hook-run.py"
        if failure == "missing-script":
            script.unlink()
        elif failure == "bad-python":
            invalid = tmp_path / "invalid.exe"
            invalid.touch()
            rig.launcher.with_name("door.python.txt").write_text(str(invalid), encoding="utf-8")
            env["PATH"] = str(tmp_path)
        else:
            script.write_text(_CRASH, encoding="utf-8")
        args = ["--stdin-hook", "hooks.preuse_bash_dispatch"]
        payload = _payload(rig, "git push origin main")
        with rig.engine("stopped"), _serving(rig) as serve:
            for ident, installed in enumerate((named_first, not named_first), 1):
                call = named if installed else {}
                serve.send(ident, args, payload, env=call)
                if installed and failure == "crash":
                    assert "git push" in _reason(serve.answer(ident)["out"])
                else:
                    serve.dropped(ident, "the guard could not be started")
                code, out, err = _one_shot(rig, args, payload, env=call)
                assert code == 0, err
                if installed:
                    assert "git push" in _reason(out)
                else:
                    assert _reason(out) is None and "guard did not run" in json.loads(out)["systemMessage"]
            assert serve.end() == 0
            answered = {1 if named_first else 2} if failure == "crash" else set()
            assert set(serve.answers) == answered
        rows = (rig.settings / "state" / "door-fail-open.log").read_text(encoding="utf-8").splitlines()
        assert rows and all("session=hrsc-session " in row for row in rows)
    finally:
        shutil.rmtree(rig.runtime, ignore_errors=True)


def _says(stdout: str, code: int = 0) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"stdout": stdout, "stderr": "", "exit_code": code}}) + "\n").encode()


_NOT_RUN = '{"systemMessage": "coordinator: guard did not run -- its worker died."}'
_NOT_IN_TIME = '{"systemMessage": "coordinator: guard did not finish in time; allowed, not evaluated."}'
_UNSTAMPED = json.dumps(hook_http.unreachable_response("PreToolUse", "dispatch refused: no build stamp (code=-32005)"))
_COLD = {"crashed": "raise SystemExit(1)\n", "silent": "pass\n", "not-run": f"print({_NOT_RUN!r})\n",
         "out-of-time": f"print({_NOT_IN_TIME!r})\n", "unstamped": f"print({_UNSTAMPED!r})\n"}


@pytest.mark.parametrize("cold", _COLD.values(), ids=_COLD)
@pytest.mark.parametrize("reply", [
    "absent", b"", _error(-32011, "engine token skew"), _error(-32010, "every dispatch worker (8) has held a task past 5s"),
    _error(-32004, "warm dispatch indeterminate [worker_died: op='hooks.dispatch_event'"), _error(-32005, "no build stamp"),
], ids=["engine-down", "connection-lost", "other-engine", "every-worker-busy", "worker-died", "unstamped-engine"])
def test_a_cold_judge_that_gives_no_verdict_either_lets_no_forced_push_pass(ask, reply, cold):
    assert _PUSH in (_reason(ask(reply, cold, _PUSH)) or "")
    assert _reason(ask(reply, cold, "git status")) is None


@pytest.mark.parametrize("reply", [_says(_NOT_RUN), _says(_NOT_IN_TIME), _says(_UNSTAMPED)], ids=["not-run", "out-of-time", "unstamped"])
def test_an_engine_that_answers_without_a_verdict_lets_no_forced_push_pass(ask, reply):
    assert _PUSH in (_reason(ask(reply, _HANG, _PUSH)) or "")
    refused = "Run it again" in (_reason(ask(reply, _HANG, "git reset --hard")) or "")
    assert refused == (b"in time" in reply)
    assert _reason(ask(reply, _HANG, "git status")) is None


def test_a_decision_beside_the_note_stands(ask):
    decided = {"systemMessage": "coordinator: guard did not run -- one of several.", "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "judged"}}
    assert _reason(ask(_says(json.dumps(decided)), _HANG, _PUSH)) == "judged"


def test_a_delete_of_a_root_or_home_is_refused_as_on_the_python_side(ask, monkeypatch, tmp_path):
    """The commands of `test_hook_run_engine_down_passes_loudly.py`, with no judge at all."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    refused = [
        "rm -rf /", "rm -rf build /", "rm -rf / 2>&1 | tee $LOG", f'rm -rf "{home.as_posix()}"', 'rm -rf "$HOME"', "rm -rf $HOME/*",
        "cd $HOME && rm -rf .", "D=/; cd $D && rm -rf *", 'D=/; rm -rf "$D"', """bash -c 'D=/; rm -rf "$D"'""", "echo / | xargs rm -rf",
        "ssh box 'rm -rf /'",
    ]
    passed = ["rm -rf build", "rm -rf build other", "cd $HOME && rm -rf build", 'rm -rf "$HOME/build" | tee $LOG', "rm -rf '$D'",
              "ssh box 'rm -rf ~/builds/x'", 'D=build; rm -rf "$D"']
    wrong = []
    for op in ("hooks.dispatch_event", "hooks.preuse_bash_dispatch"):
        for command in refused + passed:
            for cold in (None, _CRASH):
                if bool(_reason(ask("absent", cold, command, op=op))) != (command in refused):
                    wrong.append((op, command, cold))
    assert not {command for _, command, _ in wrong}


_NOT_TOLD = [
    ("Bash", 'rm -rf "$X/y"'), ("Bash", "rm -rf $(echo /)"), ("Bash", "D=a; (D=/); rm -rf $D"), ("Bash", "for D in / a; do rm -rf $D; done"),
    ("Bash", 'D="a /"; rm -rf $D'), ("Bash", "read -r D; rm -rf $D"), ("Bash", "D=/h; D+=ome; rm -rf $D"), ("Bash", "cd $W && rm -rf build"),
    ("Bash", "eval 'rm -rf $Q'"), ("Bash", "rm -rf ${D:-/}"), ("Bash", "sudo xargs rm -rf < f"), ("PowerShell", "Remove-Item -Recurse $env:FOO\\x"),
    ("PowerShell", '$d="C:\\"; ri -r $d'), ("PowerShell", "Get-ChildItem x | Remove-Item -Recurse"),
]
_TOLD = [
    ("Bash", 'S=/tmp/x/y; rm -rf "$S/a" "${S}/b"'), ("Bash", "rm -f $X"), ("Bash", 'echo "rm -rf $X"'), ("Bash", "ls | xargs rm -f"),
    ("Bash", "D=/tmp/q/w; cd $D && rm -rf out"), ("Bash", "if true; then D=/tmp/a/b; rm -rf ${D:?}; fi"), ("Bash", "cd $W; rm -rf /tmp/a/b"),
    ("Bash", "cat > n.txt <<EOF\nrm -rf $X\nEOF"), ("PowerShell", "Remove-Item -Recurse .\\build | Out-Null"), ("PowerShell", "Remove-Item $x"),
]


def test_a_delete_whose_target_nobody_can_tell_is_refused(ask, monkeypatch):
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    said = {row: _reason(ask("absent", None, row[1], row[0])) for row in _NOT_TOLD + _TOLD}
    assert {row for row, why in said.items() if why} == set(_NOT_TOLD)
    assert all("write the path out" in said[row] for row in _NOT_TOLD)
    assert _reason(ask("absent", None, _NOT_TOLD[0][1], engine_ref="none")) is None, "nothing is installed"
    assert _reason(ask("absent", _ALLOWS, *reversed(_NOT_TOLD[0]))) is None, "Python judged it"
    assert _reason(ask("absent", None, _NOT_TOLD[0][1], env={"COORDINATOR_ALLOW_RM": "1"})) is None


_REFUSAL = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": "judged"}})
_UNREADABLE = {"half": _REFUSAL[:60], "text": "Traceback (most recent call last):", "array": "[]", "other-object": '{"error": "ImportError"}',
               "note-first": "warning: x\n" + _REFUSAL, "two": "{}\n" + _REFUSAL}


@pytest.mark.parametrize("text", _UNREADABLE.values(), ids=_UNREADABLE)
def test_an_answer_the_host_cannot_read_is_no_verdict(ask, text):
    assert _PUSH in (_reason(ask("absent", f"print({text!r})", _PUSH)) or "")
    assert _PUSH in (_reason(ask(_says(text), _HANG, _PUSH)) or "")
    for reply, cold in (("absent", f"print({text!r})"), (_says(text), _HANG)):
        assert json.loads(ask(reply, cold, "git status"))["systemMessage"]


def test_a_refusal_counts_whatever_the_status_beside_it(ask):
    for command in (_PUSH, "git status"):
        assert _reason(ask("absent", f"print({_REFUSAL!r})\nraise SystemExit(1)", command)) == "judged"
        assert _reason(ask(_says(_REFUSAL, 3), _HANG, command)) == "judged"


@pytest.mark.parametrize("command", [
    "/usr/bin/git push -f", "git.exe push -f", "sudo git push -f", "timeout 60 git push -f", "{ git push -f; }",
    "if true; then git push -f; fi", "for b in a; do git push -f origin $b; done", "bash -c 'git push -f'", 'echo "$(git push -f)"',
    "git --git-dir /x push -f", "2>/dev/null git push -f", "2> /dev/null git push -f", "git push>log",
    "git branch -df x", "git branch -d -f x", "git branch -qD x", "git branch --delete -f x", "sudo git stash clear",
    "until git push -f; do sleep 1; done", "function f { git push -f; }; f", "find . -exec git push -f \\;", "bash <<< 'git push -f'",
    "echo 'git push -f' | sh", "ssh box 'git push -f'", "trap 'git push -f' EXIT", "su -c 'git push -f' bob", "2>&1 git push -f",
    "git $'push' -f", "git -c alias.p='push -f' p", "G=git; $G push -f", "$(which git) push origin +main", "${GIT:-git} push --force-with-lease", "gh -R a/b pr merge 7", "/usr/bin/gh release create v1", "p4 -u me submit",
])
def test_the_closed_list_knows_each_spelling(ask, command):
    assert "DENIED" in (_reason(ask("absent", _CRASH, command)) or "")


@pytest.mark.parametrize("command", ["& git push -f", "if ($true) { git push -f }", "git.exe push -f;", "cmd /c git push -f",
                                     "Start-Process git -ArgumentList 'push','-f'", "& $git push --force", "iex 'git push -f'"])
def test_the_closed_list_knows_powershells_spellings(ask, command):
    assert "DENIED" in (_reason(ask("absent", _CRASH, command, "PowerShell")) or "")


@pytest.mark.parametrize("command", [
    "ssh box 'ls /etc'", "echo 'git push -f'; ls", "find . -exec grep push {} \\;", "2>&1 echo 5 git push", "echo sudo git push -f", "$EDITOR push.txt", "$X push origin main", "docker push -f x", "git log --grep push", "git branch -f x main", "git branch --format=%(refname)", "git stash push -m drop",
    "gh pr view 7", "p4 changes -s submitted", "grep -r 'git push' docs", "git commit -m 'bash -c \"git push\"'",
])
def test_what_only_mentions_a_form_of_the_closed_list_passes(ask, command):
    assert _reason(ask("absent", _CRASH, command)) is None


def test_a_system_folder_and_another_users_home_are_not_deleted_unjudged(ask):
    for command in ("rm -rf /etc", "rm -rf /home", "rm -rf /usr/lib/", "rm -rf /var/*", "rm -rf ~root", "sudo rm -rf /c/Windows"):
        assert "recursive delete" in (_reason(ask("absent", _CRASH, command)) or ""), command
        assert _reason(ask("absent", _CRASH, command, env={"COORDINATOR_ALLOW_RM": "1"})) is None
    for command in ("rm -rf /opt/x", "rm -rf /var/lib/x", "rm -rf build", "rm /etc/x"):
        assert _reason(ask("absent", _CRASH, command)) is None, command


@pytest.mark.parametrize("size", [100, 70_000, 300_000])
def test_a_helper_that_never_reads_holds_nobody(ask, size):
    import time

    began = time.monotonic()
    reason = _reason(ask("absent", "import time\ntime.sleep(60)\n", _PUSH, tool_input={"command": _PUSH, "description": "x" * size}))
    assert _PUSH in reason and time.monotonic() - began < 10


@pytest.mark.parametrize("where", ["sidecar", "pointer"])
@pytest.mark.parametrize("kind", ["empty", "blank", "folder", "too-long"])
def test_a_damaged_name_of_the_engine_is_a_damaged_install(door, tmp_path, monkeypatch, where, kind):
    import shutil
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    harness = _Harness(door, tmp_path, _DENIES, monkeypatch)
    exe = tmp_path / ("other-" + harness._exe.name)
    shutil.copyfile(door, exe)
    exe.chmod(0o700)
    file = tmp_path / "door.engine-root.txt" if where == "sidecar" else harness.home / "machine-local" / ".agent-klabauter-root"
    file.parent.mkdir(exist_ok=True)
    file.mkdir() if kind == "folder" else file.write_text({"empty": "", "blank": " \n", "too-long": "/x" * 5000}[kind])
    env = dict(os.environ, COORDINATOR_DOOR_STDIN_MODE="hook")
    env.pop("COORDINATOR_DOOR_ENGINE_ROOT", None)
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": _PUSH}}
    try:
        out = subprocess.run([str(exe), "hooks.dispatch_event"], input=json.dumps(event).encode(), capture_output=True, env=env,
                             timeout=60, **no_console_creationflags()).stdout.decode()
    finally:
        harness.close()
    assert _PUSH in (_reason(out) or "")


@pytest.mark.parametrize("command", ["rm -rf ~", "sudo git push -f", "git push -f", "git branch -df x"])
def test_a_command_too_long_to_read_is_not_taken_for_harmless(ask, command):
    long = "; echo " + "x" * 70_000
    assert _reason(ask("absent", _CRASH, command + long)), command
    assert _reason(ask("absent", _CRASH, "ls" + long)) is None
    assert json.loads(ask("absent", _ALLOWS, "sudo git push" + long)) == {}
