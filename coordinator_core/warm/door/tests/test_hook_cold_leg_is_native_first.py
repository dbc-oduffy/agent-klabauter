"""A hook call the server did not answer is judged by the installed native program; Python only after that fails.

That holds for a release that routes `hook-run`. Without that line in `routes.txt` every such call is Python's. When Python is
late too, a command that loses work is still refused if the server's worker died; with the connection lost or no server
at all it passes with a warning (ruling 2026-12-23-git-reset-clean-without-verdict).

Every command below is question text on the door's stdin; nothing runs it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from coordinator_core.install import native_engine
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.warm import hook_http
from coordinator_core.warm.door.tests import test_hook_post_delivery_reverdicts_cold as harness
from coordinator_core.warm.door.tests.test_hook_post_delivery_reverdicts_cold import (  # noqa: F401 -- fixtures
    built_door,
    repo,
    runtime_base,
)
from coordinator_core.warm.tests.work_loss_forms import FORMS

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_NATIVE = Path(__file__).resolve().parents[3] / "native"
_PYTHON_SAID = {"systemMessage": "python was asked"}
_ROUTE = "command hook-run"
_LOSES = ("git push --force origin main", "git clean -fd", "git reset --hard", "rm -rf state")


@pytest.fixture
def ask(built_door, tmp_path, runtime_base, repo, monkeypatch):
    system = native_engine.target()
    if system is None or not (_NATIVE / system / "routes.txt").is_file():
        pytest.skip("this release carries no native engine for this system")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    monkeypatch.setattr(harness, "_OP", "hooks.dispatch_event")
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", f"print({json.dumps(json.dumps(_PYTHON_SAID))})\n")
    given = harness._payload
    root = harness._engine_root(tmp_path)
    shutil.copytree(_NATIVE / system, root / "coordinator_core" / "native" / system)
    routes = root / "coordinator_core" / "native" / system / "routes.txt"
    others = [line for line in routes.read_text(encoding="utf-8").splitlines() if line != _ROUTE]

    def route(*more: str) -> None:
        routes.write_text("\n".join([*others, *more, ""]), encoding="utf-8")
        native_engine.install(root, home)

    home = tmp_path / "settings-home"
    route(_ROUTE)

    def call(command: str, mode: str = "closes-after-request", **payload):
        body = {**json.loads(given(command, repo)), **payload}
        monkeypatch.setattr(harness, "_payload", lambda _command, _cwd: json.dumps(body).encode())
        if mode == "no-server":
            env = harness._hook_env(root, COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base))
            proc = subprocess.run([str(built_door(root)), harness._OP], input=json.dumps(body).encode(), capture_output=True,
                                  env=env, cwd=str(repo), timeout=60, **no_console_creationflags())
        else:
            proc = harness._run_door(built_door, root, runtime_base, mode, command, repo)
        assert proc.returncode == 0, proc.stderr
        text = proc.stdout.decode("utf-8").strip()
        # A host takes plain text for some events, PreCompact among them.
        return (json.loads(text) if text.startswith("{") else {"plain": text}) if text else {}

    entry = root / "coordinator" / "bin" / "hook-run.py"
    call.route = route
    call.entry = entry
    call.rewrite = lambda: entry.write_text(harness._COLD_ENTRYPOINT, encoding="utf-8")
    call.home = home
    call.program = next(home.glob("native/*/engine*"))
    yield call
    # trap: two copies of a 60 MB program for each test fill a disk.
    for copies in (home / "native", root / "coordinator_core" / "native"):
        shutil.rmtree(copies, ignore_errors=True)


@pytest.mark.parametrize("mode", harness._MODES)
@pytest.mark.parametrize("command", _LOSES)
def test_the_native_program_refuses_what_the_server_did_not_judge(ask, repo, mode, command):
    answer = ask(command, mode)
    assert harness._hso(answer).get("permissionDecision") == "deny", answer
    assert (repo / "state" / "handoffs" / "unsaved-baton.md").exists()


@pytest.mark.parametrize("command", _LOSES)
def test_without_the_route_a_lost_worker_and_a_late_python_still_refuse(ask, repo, monkeypatch, command):
    ask.route()
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", "import time\ntime.sleep(30)\n")
    ask.rewrite()
    answer = ask(command, "answers-32004")
    assert harness._hso(answer).get("permissionDecision") == "deny", answer
    assert (repo / "state" / "handoffs" / "unsaved-baton.md").exists()


def test_a_harmless_command_passes_without_python(ask):
    assert ask("ls") == {}


def test_python_is_asked_when_native_is_switched_off(ask):
    native_engine.switch(ask.home, on=False)
    assert ask("ls") == _PYTHON_SAID


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize(
    "script",
    ["exit 3", "kill -9 $$", "sleep 30", "cat >/dev/null; echo '{\"systemMessage\": \"Not checked: no rule\"}'"],
    ids=["fails", "dies", "hangs", "checked-nothing"],
)
def test_python_is_asked_when_the_native_program_does_not_judge(ask, script):
    ask.program.unlink()
    ask.program.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    ask.program.chmod(0o755)
    assert ask("ls") == _PYTHON_SAID


def test_a_recording_call_is_not_judged_again(ask):
    assert "guard" in json.dumps(ask("ls", hook_event_name="PostToolUse"))


_ONCE = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStart", "SubagentStop", "SessionEnd", "PreCompact")


def _stand_in(ask, script: str) -> Path:
    """In the program's place: notes each start, then runs `script`."""
    starts = ask.home / "starts"
    ask.program.unlink()
    ask.program.write_text(f"#!/bin/sh\necho start >> '{starts}'\ncat >/dev/null\n{script}\n", encoding="utf-8")
    ask.program.chmod(0o755)
    return starts


@pytest.mark.parametrize("event", _ONCE)
def test_without_a_server_every_event_goes_to_the_native_program(ask, event):
    assert ask("ls", "no-server", hook_event_name=event) != _PYTHON_SAID


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("event", _ONCE)
def test_an_event_with_effects_is_started_once_and_never_twice(ask, event):
    starts = _stand_in(ask, "echo '{\"systemMessage\": \"Not checked: a role text may say so\"}'")
    assert "a role text" in json.dumps(ask("ls", "no-server", hook_event_name=event))
    assert starts.read_text().split() == ["start"]
    _stand_in(ask, "exit 3")
    answer = json.dumps(ask("ls", "no-server", hook_event_name=event))
    assert "python was asked" not in answer and "guard" in answer
    assert "did not finish this event" in (ask.home / "state" / "door-fail-open.log").read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_a_guard_of_any_tool_still_asks_python_when_the_program_fails(ask):
    _stand_in(ask, "exit 3")
    assert ask("ls", "no-server", tool_name="Agent") == _PYTHON_SAID


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("event", _ONCE)
def test_an_event_the_server_may_have_done_is_not_done_again(ask, event):
    starts = _stand_in(ask, "echo '{}'")
    ask("ls", "closes-after-request", hook_event_name=event)
    assert not starts.exists()


def test_python_has_time_for_a_session_start_when_there_is_no_program(ask, monkeypatch):
    native_engine.switch(ask.home, on=False)
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", "import time\ntime.sleep(1.5)\n" + harness._COLD_ENTRYPOINT)
    ask.rewrite()
    assert ask("ls", "no-server", hook_event_name="SessionStart") == _PYTHON_SAID


@pytest.mark.parametrize("event, is_told", [("SessionStart", True), ("UserPromptSubmit", False)])
def test_a_session_without_its_role_text_is_told_so(ask, monkeypatch, event, is_told):
    native_engine.switch(ask.home, on=False)
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", "raise SystemExit(1)\n")
    ask.rewrite()
    answer = ask("ls", "no-server", hook_event_name=event)
    for told in (answer["systemMessage"], harness._hso(answer)["additionalContext"]):
        assert ("NO role text" in told) == is_told, answer


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("payload", [
    {"hook_event_name": "SessionStart", "source": "startup"},
    {"tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "x"}}},
], ids=["role-text", "submission"])
def test_what_happens_once_gets_the_time_it_needs(ask, payload):
    starts = _stand_in(ask, "sleep 2.5; echo '{\"systemMessage\": \"done\"}'")
    assert ask("ls", "no-server", **payload) == {"systemMessage": "done"}
    assert starts.read_text().split() == ["start"]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_a_submission_that_the_program_lost_is_not_made_again(ask):
    starts = _stand_in(ask, "exit 3")
    answer = ask("ls", "no-server", tool_name="Workflow", tool_input={"name": "coordinator:engine-ask", "args": {"ask": "x"}})
    assert answer != _PYTHON_SAID and starts.read_text().split() == ["start"], answer


_POINTER = "You are the EM for this session.\\nEM resources: <coordinator plugin>/docs"
_CONTEXT = '"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "%s"}'


@pytest.mark.parametrize("said, is_told", [
    ("{" + _CONTEXT % _POINTER + "}", True),
    ('{"systemMessage": "kept", ' + _CONTEXT % _POINTER + "}", True),
    ("{" + _CONTEXT % _POINTER + ', "systemMessage": "kept"}', True),
    ('{"systemMessage": "kept"}', True),
    ("{}", True),
    ("{" + _CONTEXT % "## Your Role\\n\\nYou are" + "}", False),
])
def test_an_answer_from_python_says_that_the_role_text_is_missing(ask, monkeypatch, tmp_path, said, is_told):
    native_engine.switch(ask.home, on=False)
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", f"print({said!r})\n")
    ask.rewrite()
    before = json.loads(said)
    assert ask("ls", "no-server", hook_event_name="SessionStart") == before, "a plugin without the text"
    (plugin / "snippets" / "agent-role-em.md").write_text("## Your Role")
    assert ask("ls", "no-server", hook_event_name="UserPromptSubmit") == before
    after = ask("ls", "no-server", hook_event_name="SessionStart")
    if not is_told:
        assert after == before
        return
    person, session = after["systemMessage"], after["hookSpecificOutput"]["additionalContext"]
    assert "NO role text" in person and "NO role text" in session and "agent-role-em.md" in session
    assert person.endswith(before.get("systemMessage", ""))
    assert session.endswith(before.get("hookSpecificOutput", {}).get("additionalContext", ""))


@pytest.mark.parametrize("env, payload", [
    ({"COORDINATOR_AGENT_ROLE": "Reviewer"}, {}),
    ({"COORDINATOR_AGENT_WORKER": "1"}, {}),
    ({"COORDINATOR_PARENT_SESSION_ID": "another"}, {}),
    ({}, {"agent_id": "a1"}),
], ids=["role", "marked", "child", "payload"])
def test_a_worker_is_not_sent_to_the_role_of_an_em(ask, monkeypatch, tmp_path, env, payload):
    native_engine.switch(ask.home, on=False)
    (tmp_path / "plugin" / "snippets").mkdir(parents=True)
    (tmp_path / "plugin" / "snippets" / "agent-role-em.md").write_text("## Your Role")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "plugin"))
    assert "NO role text" in ask("ls", "no-server", hook_event_name="SessionStart")["systemMessage"]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert ask("ls", "no-server", hook_event_name="SessionStart", **payload) == _PYTHON_SAID


@pytest.mark.parametrize("text, is_told", [
    ("You are the EM for this session.\nEM resources: <coordinator plugin>/docs", True),
    ("The role of an errand.\nEM resources: <coordinator plugin>/docs", False),
], ids=["python", "native"])
def test_an_answer_that_a_server_got_from_python_says_it_too(ask, monkeypatch, tmp_path, text, is_told):
    (tmp_path / "plugin" / "snippets").mkdir(parents=True)
    (tmp_path / "plugin" / "snippets" / "agent-role-em.md").write_text("## Your Role")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "plugin"))
    said = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    result = {"stdout": json.dumps(said), "stderr": "", "exit_code": 0}
    monkeypatch.setattr(harness, "_WORKER_DIED", json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}) + "\n")
    answer = ask("ls", "answers-32004", hook_event_name="SessionStart")
    assert ("NO role text" in answer.get("systemMessage", "")) == is_told, answer
    assert harness._hso(answer)["additionalContext"].endswith(text)


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("mode", harness._MODES)
@pytest.mark.parametrize("tool", ["mcp__editor__submit", "EnterWorktree", "Monitor"])
def test_any_tool_is_judged_when_the_server_gave_no_verdict(ask, mode, tool):
    starts = _stand_in(ask, "echo '{\"systemMessage\": \"judged\"}'")
    assert ask("ls", mode, tool_name=tool) == {"systemMessage": "judged"}
    assert starts.read_text().split() == ["start"]
    starts = _stand_in(ask, "exit 3")
    answer = ask("ls", mode, tool_name=tool)
    assert answer != _PYTHON_SAID and answer["systemMessage"], "Python's list does not name it"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("mode", harness._MODES)
def test_a_submission_that_a_server_may_have_is_asked_nowhere_again(ask, mode):
    starts = _stand_in(ask, "echo '{}'")
    ask("ls", mode, tool_name="Workflow", tool_input={"name": "coordinator:engine-ask", "args": {"ask": "x"}})
    assert not starts.exists() or not starts.read_text()


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_a_slow_program_is_waited_for_when_there_is_no_python(ask):
    starts = _stand_in(ask, "sleep 2.5; echo '{\"systemMessage\": \"judged\"}'")
    assert ask("ls", "no-server") == _PYTHON_SAID
    ask.entry.unlink()
    assert ask("ls", "no-server") == {"systemMessage": "judged"}
    assert starts.read_text().split() == ["start"] * 2


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("sign, counted_by", [(b"", "program"), (b" ", "server")])
def test_the_program_counts_a_call_only_if_the_server_let_it_go(ask, monkeypatch, sign, counted_by):
    """A server that promised a sign and gave none does nothing once the door hung up; one that gave it may do the work."""

    class Signing(harness._StubServer):
        def __init__(self, path, _reply):
            (path.parent / "warm.json").write_text(json.dumps({"pid": os.getpid(), "signs": True}), encoding="utf-8")
            self.over = threading.Event()
            super().__init__(path, sign)

        def _serve(self):
            conn, _ = self._sock.accept()
            while b"\n" not in self.request:
                self.request += conn.recv(65536)
            conn.sendall(self._reply)
            self.over.wait(0 if sign else 20)
            conn.close()

        def close(self):
            self.over.set()
            super().close()
            seen.append(self.request)

    seen = []
    monkeypatch.setattr(harness, "_StubServer", Signing)
    _stand_in(ask, "[ -n \"$COORDINATOR_GUARD_VERDICT_ONLY\" ] && who=server || who=program; echo '{\"systemMessage\": \"'$who'\"}'")
    assert ask("ls", tool_name="Write", tool_input={"file_path": "a.py", "content": "x"}) == {"systemMessage": counted_by}
    assert b'"_sign":"drop"' in seen[0]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
@pytest.mark.parametrize("end", ["exit 101", "kill -SEGV $$", "echo '{}'; exit 101"], ids=["panics", "crashes", "speaks-and-panics"])
def test_a_program_that_dies_without_python_lets_nothing_irreversible_pass(ask, mode, end):
    _stand_in(ask, end)
    ask.entry.unlink()
    assert harness._hso(ask("git push --force origin main", mode)).get("permissionDecision") == "deny"
    assert ask("ls", mode)["systemMessage"], "said, not silent"


@pytest.mark.skipif(os.name == "nt", reason="file modes and #! lines")
@pytest.mark.parametrize(
    "text, mode", [("#!/bin/sh\n", 0o644), ("\x7fELF", 0o755), ("", 0o755), ("#!/nothere\n", 0o755), (None, 0)],
    ids=["not-executable", "damaged", "empty", "no-interpreter", "gone"],
)
def test_a_promised_program_that_does_not_start_lets_nothing_irreversible_pass(ask, text, mode):
    ask.program.unlink()
    if text is not None:
        ask.program.write_text(text, encoding="utf-8")
        ask.program.chmod(mode)
    assert ask("git push --force origin main", "no-server") == _PYTHON_SAID
    ask.entry.unlink()
    said = ask("ls", "no-server")["systemMessage"]
    assert "was found" in said and "not found" not in said
    assert harness._hso(ask("git push --force origin main", "no-server")).get("permissionDecision") == "deny"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_a_program_that_is_switched_off_blocks_only_what_cannot_be_undone(ask):
    native_engine.switch(ask.home, on=False)
    assert ask("git push --force origin main", "no-server") == _PYTHON_SAID
    ask.entry.unlink()
    assert harness._hso(ask("git push --force origin main", "no-server")).get("permissionDecision") == "deny"
    for command in ("ls", "git reset --hard"):
        assert ask(command, "no-server")["systemMessage"]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_half_an_answer_is_none(ask):
    _stand_in(ask, "printf '{\"systemMessage\": \"hal'")
    assert ask("ls", "no-server") == _PYTHON_SAID


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_status_2_is_a_refusal_where_there_is_no_python(ask, repo, built_door, runtime_base):
    _stand_in(ask, "echo refused >&2; exit 2")
    assert ask("ls", "no-server") == _PYTHON_SAID
    ask.entry.unlink()
    with pytest.raises(AssertionError, match="refused"):
        ask("ls", "no-server")


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("mode", ["no-server", "closes-after-request"])
@pytest.mark.parametrize("end", ["gone", "kill -SEGV $$"])
def test_what_loses_only_uncommitted_work_passes_with_a_warning_and_a_line_when_nothing_can_judge(ask, mode, end):
    """external-constraint: DR-402. Asking again cannot help, and mending the engine's checkout may need the command."""
    ask.program.unlink() if end == "gone" else _stand_in(ask, end)
    assert ask("git reset --hard", mode) == _PYTHON_SAID, "Python can still judge it"
    ask.entry.unlink()
    log = ask.home / "state" / "door-fail-open.log"
    for command, form in FORMS.items():
        before = log.read_text(encoding="utf-8").count("cause=work-loss allowed, ") if log.exists() else 0
        answer = ask(command, mode)
        assert harness._hso(answer).get("permissionDecision") != "deny" and answer.get("systemMessage"), (command, answer)
        after = log.read_text(encoding="utf-8").count("cause=work-loss allowed, ")
        assert after - before == bool(form), command
    assert harness._hso(ask("git push --force origin main", mode)).get("permissionDecision") == "deny"


_OLD_SHELL_ROW = "hooks.preuse_bash_dispatch"


def _knows_the_old_row(ask, repo) -> bool:
    """A program from before the rule hands the row's name on to Python, which refuses to judge for this checkout."""
    said = subprocess.run([str(ask.program), "hook-run", "--stdin-hook", _OLD_SHELL_ROW], input=harness._payload("ls", repo),
                          capture_output=True, cwd=str(repo), timeout=60, **no_console_creationflags(),
                          env={**os.environ, "COORDINATOR_ENGINE_ROOT": str(harness._REPO), "COORDINATOR_SETTINGS_HOME": str(ask.home)})
    return json.loads(said.stdout or b"{}") == {}


@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
def test_a_hook_list_from_before_has_a_judge_without_python(ask, repo, monkeypatch, mode):
    monkeypatch.setattr(harness, "_OP", _OLD_SHELL_ROW)
    is_judged = _knows_the_old_row(ask, repo)
    ask.entry.unlink()
    assert harness._hso(ask("git push --force origin main", mode)).get("permissionDecision") == "deny"
    for command in ("git reset --hard", "git clean -fd"):
        answer = ask(command, mode)
        # external-constraint: DR-402. Without a judge these pass with a warning, unless the server's worker was lost.
        is_refused = is_judged or mode == "answers-32004"
        assert (harness._hso(answer).get("permissionDecision") == "deny") == is_refused, (command, answer)
        assert is_refused or answer["systemMessage"].startswith("Not checked: this can destroy uncommitted work"), answer
    answer = ask("ls", mode)
    assert answer == {} if is_judged else answer["systemMessage"] and "permissionDecision" not in harness._hso(answer)


_NOT_JUDGED = {
    "unstamped": hook_http.unreachable_response("PreToolUse", "dispatch refused: no build stamp (code=-32005)"),
    "not-run": {"systemMessage": "coordinator: guard did not run -- its worker died."},
    "out-of-time": {"systemMessage": "coordinator: guard did not finish in time; allowed, not evaluated."},
}


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("op", ["hooks.dispatch_event", _OLD_SHELL_ROW])
@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
@pytest.mark.parametrize("said", _NOT_JUDGED.values(), ids=_NOT_JUDGED)
def test_a_program_that_says_no_guard_ran_has_not_judged(ask, monkeypatch, op, mode, said):
    monkeypatch.setattr(harness, "_OP", op)
    _stand_in(ask, f"cat <<'EOF'\n{json.dumps(said)}\nEOF")
    assert ask("ls", mode) == _PYTHON_SAID
    ask.entry.unlink()
    assert harness._hso(ask("git push --force origin main", mode)).get("permissionDecision") == "deny"
    for command in ("ls", "git reset --hard"):
        lost = mode == "answers-32004" and command != "ls"
        answer = ask(command, mode)
        assert (harness._hso(answer).get("permissionDecision") == "deny") == lost, (command, answer)
        assert lost or answer["systemMessage"], "said, not silent"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("end", ["gone", "exit 1", "kill -SEGV $$"])
@pytest.mark.parametrize("mode", ["no-server", *harness._MODES])
def test_a_hook_list_from_before_refuses_the_closed_list_without_any_judge(ask, monkeypatch, mode, end):
    monkeypatch.setattr(harness, "_OP", _OLD_SHELL_ROW)
    if end == "gone":
        ask.program.unlink()
    else:
        _stand_in(ask, end)
    assert ask("git push --force origin main", mode) == _PYTHON_SAID or mode != "no-server"
    ask.entry.unlink()
    assert harness._hso(ask("git push --force origin main", mode)).get("permissionDecision") == "deny"
    for command in ("ls", "git reset --hard"):
        lost = mode == "answers-32004" and command != "ls"
        assert (harness._hso(ask(command, mode)).get("permissionDecision") == "deny") == lost, command


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("op, event, tool, is_asked", [
    ("hooks.preuse_write_dispatch", "PreToolUse", "Write", True),
    ("hooks.guard_editor_python_direct", "PreToolUse", "mcp__editor__run", True),
    ("hooks.preuse_write_dispatch", "PreToolUse", "Workflow", False),
    ("hooks.submit_engine_ask", "PreToolUse", "Agent", False),
    ("hooks.foreign_hook_warm", "PreToolUse", "Bash", False),
    ("hooks.Bad-Name", "PreToolUse", "Bash", False),
    ("hooks.taskstop_launch_recorder", "PostToolUse", "Bash", False),
])
def test_an_old_check_is_asked_by_its_own_name_and_only_before_a_tool(ask, monkeypatch, op, event, tool, is_asked):
    monkeypatch.setattr(harness, "_OP", op)
    starts = _stand_in(ask, "echo \"$*\" >> \"$0.asked\"; echo '{}'")
    asked = Path(f"{ask.program}.asked")
    ask("ls", "no-server", hook_event_name=event, tool_name=tool)
    assert starts.exists() == is_asked
    if is_asked:
        assert asked.read_text(encoding="utf-8").split() == ["hook-run", "--stdin-hook", op]
    before = starts.read_text(encoding="utf-8") if is_asked else ""
    ask("ls", "closes-after-request", hook_event_name=event, tool_name=tool)
    assert (starts.read_text(encoding="utf-8") if starts.exists() else "") == before, "the server may have done it"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("python", ["fails", "gone"])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("op", ["hooks.dispatch_event", _OLD_SHELL_ROW])
def test_worker_lost_and_the_native_judge_failed(ask, monkeypatch, tool, op, python):
    from coordinator_core.warm.server import _ask_cold

    reply = (json.dumps(_ask_cold({"id": 1, "method": "invoke.from_argv"}, "the worker died answering it", None)) + "\n").encode()
    stub = harness._StubServer
    monkeypatch.setattr(harness, "_StubServer", lambda path, _reply: stub(path, reply))
    monkeypatch.setattr(harness, "_OP", op)
    monkeypatch.setattr(harness, "_COLD_ENTRYPOINT", "raise SystemExit(1)\n")
    _stand_in(ask, "exit 1")
    ask.entry.unlink() if python == "gone" else ask.rewrite()
    for command in ("git branch -D topic", "git stash drop", "git push --force origin main"):
        answer = harness._hso(ask(command, tool_name=tool))
        assert answer.get("permissionDecision") == "deny" and command in answer["permissionDecisionReason"], answer
    ordinary = ask("git status", tool_name=tool)
    assert ordinary["systemMessage"] and harness._hso(ordinary).get("permissionDecision") != "deny"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
def test_the_refusal_names_the_command_that_puts_the_program_back(ask):
    ask.program.unlink()
    ask.entry.unlink()
    engine = ask.entry.parents[2]
    fresh = next(engine.glob("coordinator_core/native/*/engine"))
    why = harness._hso(ask("git push --force origin main", "no-server"))["permissionDecisionReason"]
    assert f'Repair: `{fresh} engine-roll --repair {engine}`. If the repair fails, ask the Group EM.' in why, why
    assert "Reinstall" not in why
    fresh.unlink()
    why = harness._hso(ask("git push --force origin main", "no-server"))["permissionDecisionReason"]
    assert "Reinstall the engine. If the repair fails" in why and "Repair:" not in why
