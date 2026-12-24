"""The git forms that destroy uncommitted work are refused when a reached engine gives no verdict in time, and only
then (state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md, 2026-12-24-forced-checkout-without-verdict.md).
Commands are question text; nothing runs them."""

from __future__ import annotations

import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import _unjudged_work_loss as loss
from coordinator_core.hooks import event_dispatch, preuse_bash_dispatch
from coordinator_core.warm import dispatch_ack, hook_http, server
from coordinator_core.warm.tests.work_loss_forms import FORMS, OVERRIDES

_REFUSED = [
    "git reset --hard", "git reset --hard HEAD~1", "git clean -fd", "git clean -xdf", "git clean --force -d",
    "git -C sub -c a.b=c reset --hard origin/x", "ls && git clean -f; echo x", "bash -c 'git reset --hard'",
    "C:/tools/git.exe reset --hard", "GIT_DIR=x git reset -q --hard",
]
_PASS = [
    "git reset --soft HEAD~1", "git reset --mixed", "git reset", "git reset -- --hard", "git clean -n", "git clean -nfd",
    "git clean -fd --dry-run", "git clean -d", "git clean -d -ef", 'git commit -m "then git reset --hard"',
    "echo git reset --hard", "git commit -F - <<'EOF'\ngit clean -fd\nEOF", "ls -la",
]
#: Every guard refusal starts with it.
_SAID = "[coordinator] "


@pytest.mark.parametrize("command", _REFUSED)
def test_a_destroying_form_is_found(command):
    assert loss.form_of(command)


@pytest.mark.parametrize("command", _PASS)
def test_another_command_is_not(command):
    assert loss.form_of(command) is None


@pytest.mark.parametrize("command, powershell", [
    ("GIT reset --hard", False), ("Git.exe Clean -f && git clean -f", False), ('echo "$(git reset --hard)"', False),
    ('echo "`git reset --hard`"', False), ("x=`git clean -fd`", False), ('echo "$(echo "$(git reset --hard)")"', False),
    ("git reset `\n  --hard", True), ("git reset `\r\n  --hard", True), ('"$(git clean -fd)"', True),
    ("git clean -f -e -n", False), ("git clean -fe -n", False), ("git clean -f --exclude -n", False),
    ("git clean -fd>out.txt", False), ("pwsh -Command 'git reset `\n --hard'", False),
])
def test_other_spellings_of_a_destroying_form_are_found(command, powershell):
    assert loss.form_of(command, powershell)


@pytest.mark.parametrize("command, powershell", [
    ("echo '$(git reset --hard)'", False), ("echo '`git reset --hard`'", False),
    ('git commit -m "use \\`git reset --hard\\` with care"', False), ("ls # then; git reset --hard", False),
    ("git commit -m \"$(cat <<'EOF'\nnever; git reset --hard\nit's `git clean -fd`\nEOF\n)\"", False),
    ('git commit -m "use `git reset --hard` with care"', True),
    ("git commit -m @'\ndon't\ngit reset --hard\n'@", True), ("git clean -n -e x", False),
])
def test_text_the_shell_does_not_run_is_no_command(command, powershell):
    assert loss.form_of(command, powershell) is None


def test_a_command_too_long_to_read_passes():
    assert loss.form_of("git reset --hard; echo " + "x" * loss._MAX_COMMAND) is None


@pytest.mark.parametrize("command, form", FORMS.items())
def test_the_shared_table(command, form):
    assert loss.form_of(command) == form
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    assert loss.refusal({**payload, "env": {}}) == (loss.REFUSAL if form else None)
    assert loss._OVERRIDES == OVERRIDES
    for name in OVERRIDES.get(form, ()):
        assert loss.refusal({**payload, "env": {name: "1"}}) is None


def _frame(shape, command, tool="Bash", env=None, session="s"):
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command},
               "session_id": session, "cwd": "/r"}
    if shape == "door":
        params = {"entrypoint": "hook-run", "argv": ["hooks.dispatch_event"], "stdin": json.dumps(payload), "cwd": "/r"}
        return {"jsonrpc": "2.0", "id": 7, "method": "invoke.from_argv", "params": params}
    payload = {**payload, "env": env} if env is not None else payload
    return {"jsonrpc": "2.0", "id": 7, "method": "hooks.dispatch_event",
            "params": {"payload": payload} if shape == "wrapped" else payload}


def _late_chain(msg):
    event = {"tool_input": {"command": "ls"}}
    out = preuse_bash_dispatch.no_verdict(event)
    if msg["method"] == "invoke.from_argv":
        out = {"stdout": json.dumps(out), "stderr": "", "exit_code": 0}
    return {"jsonrpc": "2.0", "id": 7, "result": out}


_LOST = {
    "indeterminate": lambda msg: {"jsonrpc": "2.0", "id": 7, "error": {"code": server.WARM_DISPATCH_INDETERMINATE}},
    "late-chain": _late_chain,
    "every-worker-busy": lambda msg: server._guard_held_verdict(msg, [], over_cap=False),
    "overdue-worker": lambda msg: server._hook_timeout_response(msg, 4.0),
    "sent-cold": lambda msg: server._ask_cold(msg, "no guard worker could take it", None, loss.LATE),
}


def _error(code, message="boom"):
    return lambda _msg: {"jsonrpc": "2.0", "id": 7, "error": {"code": code, "message": message}}


@pytest.fixture
def ask(monkeypatch):
    """Ask a server whose dispatch ends in `reply(msg)`; `ask.log` holds the counted events."""
    log: list = []
    monkeypatch.setattr(hook_http, "record_failure", lambda _e, cause, form, *_a: log.append((cause, form)) or ("", 0))
    monkeypatch.setattr(server, "_offload_fs", lambda fn, *args: fn(*args))
    monkeypatch.setattr(loss, "_waiting", {})
    ctx = server._ServerContext.__new__(server._ServerContext)

    def _ask(msg, reply, env=None, key=None):
        monkeypatch.setattr(ctx, "_pool_dispatch_untimed", lambda m, **_k: reply(m), raising=False)
        out = ctx._pool_dispatch(msg, caller=SimpleNamespace(env=env, session_id="s"), dispatch_key=key)
        _ask.reply = out
        assert server._NO_VERDICT_KEY not in out
        result = out.get("result") or {}
        said = json.loads(result["stdout"] or "{}") if "stdout" in result else result
        hso = said.get("hookSpecificOutput") or {}
        return hso.get("permissionDecision") == "deny" and hso["permissionDecisionReason"]

    _ask.log = log
    return _ask


@pytest.mark.parametrize("lost", _LOST)
@pytest.mark.parametrize("shape", ["door", "direct", "wrapped"])
@pytest.mark.parametrize("command, tool", [
    ("git reset --hard", "Bash"), ("git clean -fd", "PowerShell"), ("git switch -f main", "Bash"), ("git restore .", "Bash"),
])
def test_they_are_refused_whichever_way_the_verdict_was_lost(ask, lost, shape, command, tool):
    if shape == "wrapped" and lost == "sent-cold":
        pytest.skip("a wrapped frame has no cold run")
    assert loss.REFUSAL in (ask(_frame(shape, command, tool), _LOST[lost]) or "")


@pytest.mark.parametrize("lost", _LOST)
@pytest.mark.parametrize("command", ["git reset --soft HEAD~1", "git clean -n", "git restore --staged .", "ls -la"])
def test_the_rest_is_not_refused(ask, lost, command):
    assert not ask(_frame("door", command), _LOST[lost])


@pytest.mark.parametrize("command, name", [
    ("git reset --hard", "COORDINATOR_ALLOW_ORPHAN"), ("git reset --hard", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    ("git clean -fd", "COORDINATOR_OVERRIDE_GIT_CLEAN"),
])
@pytest.mark.parametrize("shape", ["door", "direct"])
def test_the_existing_overrides_hold(ask, command, name, shape):
    env = {name: "1"}
    msg = _frame(shape, command, env=env if shape == "direct" else None)
    assert not ask(msg, _LOST["indeterminate"], env=env if shape == "door" else None)


@pytest.mark.parametrize("stamped", ["late-chain", "not-dispatched", "abandoned", "nothing"])
def test_reply_key_and_journal_say_the_same(ask, monkeypatch, tmp_path, stamped):
    store = dispatch_ack.AckStore(journal_dir=str(tmp_path))
    monkeypatch.setattr(server, "_ack_store", store)
    monkeypatch.setattr(server, "_stamp_queue", queue.Queue())
    monkeypatch.setattr(server, "_stamp_writer", None)
    key = dispatch_ack.mint_key()
    assert store.admit(key, "hooks.dispatch_event")

    def _reply(msg):
        reply = _late_chain(msg)
        if stamped == "late-chain":
            server._stamp_dispatch_outcome(key, reply)
        elif stamped == "not-dispatched":
            store.stamp(key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
        elif stamped == "abandoned":
            store.stamp(key, dispatch_ack.OUTCOME_ABANDONED)
        return reply

    assert ask(_frame("direct", "git reset --hard"), _reply, key=key) == _SAID + loss.REFUSAL
    refused = ask.reply["result"]
    server._stamp_dispatch_outcome(key, {"result": {"the overdue worker": "allows"}})
    deadline = time.monotonic() + 10
    while (dispatch_ack.read_outcome(str(tmp_path), key) or {}).get("result") != refused and time.monotonic() < deadline:
        time.sleep(0.01)
    told = store.status(key)
    assert (told["outcome"], told["result"]) == (dispatch_ack.OUTCOME_RESULT, refused)
    assert dispatch_ack.read_outcome(str(tmp_path), key)["result"] == refused


def test_an_overdue_worker_that_saw_no_entry_does_not_write_over_the_refusal(monkeypatch, tmp_path):
    key = dispatch_ack.mint_key()
    real, seen = dispatch_ack._entry_exists, []

    def _refused_right_after_the_look(*args):
        seen.append(args)
        if len(seen) > 1:
            return real(*args)
        assert dispatch_ack.record_outcome(str(tmp_path), key, dispatch_ack.OUTCOME_RESULT, result={"refused": 1}, replace=True)
        return False

    monkeypatch.setattr(dispatch_ack, "_entry_exists", _refused_right_after_the_look)
    assert dispatch_ack.record_outcome(str(tmp_path), key, dispatch_ack.OUTCOME_RESULT, result={"allowed": 1})
    assert dispatch_ack.read_outcome(str(tmp_path), key)["result"] == {"refused": 1}


def test_an_outcome_is_recorded_on_a_drive_without_hard_links(monkeypatch, tmp_path):
    monkeypatch.setattr(dispatch_ack.os, "link", lambda *_a: (_ for _ in ()).throw(OSError("not supported")))
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_outcome(str(tmp_path), key, dispatch_ack.OUTCOME_RESULT, result={"ok": 1})
    assert dispatch_ack.read_outcome(str(tmp_path), key)["result"] == {"ok": 1}


def test_two_threads_writing_one_entry_use_two_files(monkeypatch, tmp_path):
    names, real = [], dispatch_ack.os.replace
    monkeypatch.setattr(dispatch_ack.os, "replace", lambda src, dst: names.append(src) or real(src, dst))
    key, both = dispatch_ack.mint_key(), threading.Barrier(2)

    def _write(n):
        both.wait(10)
        dispatch_ack.record_outcome(str(tmp_path), key, dispatch_ack.OUTCOME_RESULT, result={"n": n}, replace=True)
        both.wait(10)

    threads = [threading.Thread(target=_write, args=(n,)) for n in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(set(names)) == 2


def test_the_journal_is_corrected_once_a_reader_lets_go(monkeypatch, tmp_path):
    """Windows refuses to replace an entry that a poll has open."""
    store = dispatch_ack.AckStore(journal_dir=str(tmp_path))
    key = dispatch_ack.mint_key()
    assert store.admit(key, "hooks.dispatch_event")
    store.stamp(key, dispatch_ack.OUTCOME_RESULT, result={"allowed": 1})
    write, real, tries = store.amend(key, {"refused": 1}), dispatch_ack.os.replace, []

    def _held_twice(src, dst):
        tries.append(dst)
        if len(tries) < 3:
            raise PermissionError(dst)
        return real(src, dst)

    monkeypatch.setattr(dispatch_ack.os, "replace", _held_twice)
    assert write() is True
    assert dispatch_ack.read_outcome(str(tmp_path), key)["result"] == {"refused": 1}


@pytest.mark.parametrize("command", ["git reset --hard", "git checkout -f", "git restore ."])
def test_a_broken_import_does_not_refuse(ask, command):
    broken = preuse_bash_dispatch._cannot_evaluate({"tool_input": {"command": command}}, ImportError("x"), "import")
    assert "permissionDecision" in str(broken)
    assert not ask(_frame("direct", command), lambda _m: {"jsonrpc": "2.0", "id": 7, "result": broken})
    (cause, detail), = ask.log
    assert cause == "unjudged-broken-allowed" and "ImportError: x" in detail


def test_an_unexpected_error_is_allowed_and_its_cause_logged(ask):
    assert not ask(_frame("door", "git reset --hard"), _error(server.INTERNAL_ERROR, "ValueError: boom"))
    assert ask.log == [("unjudged-broken-allowed", "git reset --hard: ValueError: boom")]


def test_a_recycled_worker_is_a_lost_one(ask):
    """The recycle's own reply is an INTERNAL_ERROR for a read-only hook, which the door lets through."""
    msg = _frame("door", "git clean -fd")
    lost = {**server._pool_recycled_envelope(msg, {"op": "hooks.dispatch_event"}, None), server._NO_VERDICT_KEY: loss.LOST}
    assert ask(msg, lambda _m: dict(lost)) == _SAID + loss.WORKER_LOST
    assert not ask(_frame("door", "ls"), lambda _m: dict(lost))
    assert ask.log == [("unjudged-worker-lost-refused", "git clean -f")]


def test_a_refusal_of_the_guard_itself_is_kept(ask):
    said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "BLOCKED"}, "systemMessage": preuse_bash_dispatch.NO_VERDICT_NOTICE}
    assert ask(_frame("direct", "git reset --hard"), lambda _m: {"jsonrpc": "2.0", "id": 7, "result": said}) == "BLOCKED"


def test_an_error_is_no_verdict_for_a_retry(ask):
    msg = _frame("door", "git reset --hard")
    ask(msg, _LOST["indeterminate"])
    ask(msg, _error(server.INTERNAL_ERROR))
    ask(msg, lambda m: server._ask_cold(m, "cold", None))
    assert "unjudged-retry-judged" not in dict(ask.log)
    ask(msg, lambda _m: {"jsonrpc": "2.0", "id": 7, "result": {"stdout": "{}\n", "stderr": "", "exit_code": 0}})
    assert ask.log[-1] == ("unjudged-retry-judged", "git reset --hard")


@pytest.mark.parametrize("command", [
    "rm -rf ~/.claude", "git push origin main", "git branch -D topic",
    "coordinator-invoke proc.stop_own_child '{\"pid\": 4242}'",
])
def test_the_launcher_still_gets_the_indeterminate_reply_it_judges_itself(ask, command):
    """`door.c :: emit_post_delivery_failure` refuses a protected delete and its own list on this very error, and
    lets the rest pass with a warning and a log line; ending the session's own process is part of the rest."""
    assert not ask(_frame("door", command), _LOST["indeterminate"])
    assert ask.reply["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE and not ask.log


@pytest.mark.parametrize("command", ["git reset --hard", "git clean -fdx"])
def test_what_the_launcher_would_let_pass_is_refused_before_it_gets_there(ask, command):
    """Machine-a 2026-12-23 22:31Z: the same error, then a cold guard that ran out of its 500 ms, then an allow."""
    assert ask(_frame("door", command), _LOST["indeterminate"]) == _SAID + loss.REFUSAL
    assert "error" not in ask.reply and ask.reply["result"]["exit_code"] == 0


def _codex(command):
    return {"hook_event_name": "PreToolUse", "session_id": "cx", "cwd": "/nonexistent-cwd",
            "tool_name": "exec_command", "tool_input": {"command": command}}


@pytest.mark.parametrize("lost", ["late-chain", "every-worker-busy", "overdue-worker"])
def test_codex_gets_the_refusal_in_the_shape_it_accepts(ask, monkeypatch, tmp_path, lost):
    from coordinator_core.host_hooks import shim

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(shim, "_budgeted", lambda request, _secs: (ask(request, _LOST[lost]), (ask.reply, False))[1])
    out = shim.decide("codex", _codex("git reset --hard"))
    hso = out["hookSpecificOutput"]
    assert set(out) == {"hookSpecificOutput"} and set(hso) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert (hso["permissionDecision"], hso["permissionDecisionReason"]) == ("deny", _SAID + loss.REFUSAL)
    assert "deny" not in json.dumps(shim.decide("codex", _codex("git clean -n")))


@pytest.mark.parametrize("host", ["nt", "posix"])
def test_both_hosts_launchers_send_a_frame_that_is_refused(ask, host):
    """`door.c` and `door_posix.c` send the same `invoke.from_argv` frame; only the folder's spelling differs."""
    msg = _frame("door", "git reset --hard")
    cwd = "C:\\repo" if host == "nt" else "/home/u/repo"
    payload = {**json.loads(msg["params"]["stdin"]), "cwd": cwd}
    msg["params"].update(stdin=json.dumps(payload), cwd=cwd)
    assert ask(msg, _LOST["indeterminate"]) == _SAID + loss.REFUSAL
    assert ask.reply["result"]["exit_code"] == 0 and ask.reply["result"]["stdout"].endswith("\n")


def test_an_answer_that_broke_is_not_a_late_one(ask, monkeypatch):
    """A tree whose guards do not import: a refusal would block its repair, and a retry could not help."""

    def _breaks(*_a, **_k):
        raise ImportError("x")

    monkeypatch.setattr(server, "_run_dispatch", _breaks)
    ctx = server._ServerContext.__new__(server._ServerContext)
    assert not ask(_frame("door", "git reset --hard"), lambda msg: ctx._answer_question_here(msg, None, None))
    monkeypatch.setattr(server, "_run_dispatch", lambda *_a, **_k: time.sleep(1.0))
    held = lambda msg: ctx._answer_for_held_pool(msg, None, None, False, [], over_cap=False, secs=0.1)  # noqa: E731
    assert loss.REFUSAL in ask(_frame("door", "git reset --hard"), held)
    monkeypatch.setattr(server, "_run_dispatch", _breaks)
    assert not ask(_frame("door", "git reset --hard"), held)
    monkeypatch.setattr(server, "_run_dispatch", lambda *_a, **_k: time.sleep(1.0))
    assert ("unjudged-broken-allowed", "git reset --hard: ImportError: x") in ask.log
    late = ask(_frame("door", "git reset --hard"), lambda msg: ctx._answer_question_here(msg, None, None, 0.1))
    assert loss.REFUSAL in late


def test_a_chain_without_an_engine_allows_and_says_so(monkeypatch, tmp_path):
    """The cold run of a caller that reached no engine."""
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 0.4)
    monkeypatch.setattr(event_dispatch, "_call_op", lambda *_a: time.sleep(1.0))
    out = event_dispatch.dispatch_event(json.loads(_frame("door", "git reset --hard")["params"]["stdin"]))
    assert "permissionDecision" not in out["hookSpecificOutput"] and "not evaluated" in out["systemMessage"]


def test_refusals_and_their_retries_are_counted(ask):
    msg, late = _frame("door", "git reset --hard"), _LOST["indeterminate"]
    judged = lambda _m: {"jsonrpc": "2.0", "id": 7, "result": {"stdout": "{}\n", "stderr": "", "exit_code": 0}}  # noqa: E731
    ask(msg, judged)
    for reply in (late, late, judged, judged):
        ask(msg, reply)
    ask(_frame("door", "git restore ."), late, env={"COORDINATOR_OVERRIDE_GIT_REVERT": "1"})
    form = "git reset --hard"
    assert ask.log == [("unjudged-refused", form), ("unjudged-retry-refused", form), ("unjudged-retry-judged", form),
                       ("unjudged-allowed", "git restore .")]


def _stuck(msg, *_args):
    time.sleep(12.0)


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_worker_that_never_answers_ends_in_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_pool_dispatch_worker", _stuck)
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx.engine_root = tmp_path
    ctx._dispatch_pool = ctx._guard_pool = None
    ctx._dispatch_pool_lock, ctx._guard_pool_lock = threading.Lock(), threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_answer_question_here", lambda msg, *_a: server._ask_cold(msg, "stand-in", None, loss.LATE))
    try:
        assert loss.REFUSAL in json.dumps(ctx._pool_dispatch(_frame("direct", "git reset --hard")))
    finally:
        ctx._guard_pool.shutdown(wait=False, cancel_futures=True)
