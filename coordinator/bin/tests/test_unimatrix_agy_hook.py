"""Behavior pins for the agy PreToolUse hook and the leg launcher it prefixes."""
import importlib.util
import io
import json
import os
import signal
import sqlite3
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
PRETOOL = BIN / "unimatrix-agy-hook-pretool.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pre = load("unimatrix-agy-hook-pretool")
launch = load("unimatrix-agy-hook-launch")
CONV = "0cf351a3-6538-4a9b-814c-52b1b75a596c"


@pytest.fixture(autouse=True)
def _isolated_worker_markers(monkeypatch):
    for key in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def proved_root(home, monkeypatch):
    store = home / "root-store"
    store.mkdir()
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    with sqlite3.connect(store / f"{CONV}.db") as db:
        db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"used_claude",))


class _NtOs:
    """The module's `os` with only `name` forced to nt. Patching the real os.name flips
    pathlib/ctypes to their Windows classes, which cannot be built on a POSIX host."""

    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


def as_windows(monkeypatch, mod):
    monkeypatch.setattr(mod, "os", _NtOs())


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def ls_server():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    yield f"127.0.0.1:{srv.getsockname()[1]}"
    srv.close()


def run_payload(*, conv=CONV, name="run_command", cmd="ls -la"):
    return {"conversationId": conv, "toolCall": {"name": name, "args": {"CommandLine": cmd}}}


def write_leg(home, *, pid, agy_pid, ls, conv=CONV):
    d = home / "unimatrix" / "agy-legs"
    d.mkdir(parents=True)
    (d / f"{conv}.json").write_text(json.dumps(
        {"pid": pid, "conversation": conv, "endpoint": "x.sock", "ls_address": ls, "agy_pid": agy_pid}))


def test_current_leg_leaves_command_alone(home, ls_server, monkeypatch):
    write_leg(home, pid=os.getpid(), agy_pid=4242, ls=ls_server)
    stub_guard(monkeypatch, {"decision": "ask"})
    assert_bare_ask(pre.decide(run_payload(), 4242))


def _record_spawns(monkeypatch):
    started = []
    monkeypatch.setattr(pre.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(pre.subprocess, "run", lambda *a, **k: started.append(a))
    return started


@pytest.mark.parametrize("os_name", ["nt", "posix"])
@pytest.mark.parametrize("guard_answer", [{"decision": "ask"}, {"decision": "allow", "reason": "advisory"}])
def test_pending_leg_run_command_passes_through_unrewritten(home, monkeypatch, os_name, guard_answer):
    write_leg(home, pid=os.getpid(), agy_pid=4242, ls=None)
    path = home / "unimatrix" / "agy-legs" / f"{CONV}.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), mode="pending")))
    monkeypatch.setattr(pre, "os", type("_Os", (_NtOs,), {"name": os_name})())
    started = _record_spawns(monkeypatch)
    stub_guard(monkeypatch, guard_answer)
    out = pre.decide(run_payload(), 4242)
    assert "overwrite" not in out
    assert out == guard_answer
    assert started == []


def assert_bare_ask(out):
    """An ask that carries no rewrite; the guard's degrade advisory text may ride along."""
    assert out["decision"] == "ask" and "overwrite" not in out


def assert_fail_open(out):
    """The no-verdict answer: an allow whose reason keeps the fail-open benchmarks' marker."""
    assert out["decision"] == "allow" and "guard did not run" in out["reason"] and "overwrite" not in out


@pytest.mark.parametrize("payload", [
    run_payload(name="read_file"),
    run_payload(cmd=""),
    run_payload(conv="../escape"),
    {"conversationId": CONV},
    {"toolCall": None},
])
def test_non_rewrite_inputs_pass_without_overwrite(home, monkeypatch, payload):
    stub_guard(monkeypatch, {"decision": "ask"})
    assert_bare_ask(pre.decide(payload, 4242))


@pytest.mark.parametrize("payload", [[1, 2], "text", None])
def test_non_dict_payload_is_a_fail_open_allow(home, payload):
    assert_fail_open(pre.decide(payload, 4242))


def stub_guard(monkeypatch, answer):
    seen = []
    monkeypatch.setattr(pre, "run_guard", lambda raw, root: seen.append((raw, root)) or dict(answer))
    return seen


def test_guard_deny_returned_unchanged_without_overwrite(home, monkeypatch):
    deny = {"decision": "deny", "reason": "blocked"}
    seen = stub_guard(monkeypatch, deny)
    assert pre.decide(run_payload(), 4242, "/engine") == deny
    assert seen[0][1] == "/engine" and CONV in seen[0][0]


def test_guard_ask_with_reason_and_no_leg_is_the_guards_answer_unchanged(home, monkeypatch):
    stub_guard(monkeypatch, {"decision": "ask", "reason": "guard says look"})
    assert pre.decide(run_payload(), 4242) == {"decision": "ask", "reason": "guard says look"}


def test_guard_ask_with_current_leg_keeps_guard_reason_without_overwrite(home, ls_server, monkeypatch):
    write_leg(home, pid=os.getpid(), agy_pid=4242, ls=ls_server)
    stub_guard(monkeypatch, {"decision": "ask", "reason": "guard says look"})
    assert pre.decide(run_payload(), 4242) == {"decision": "ask", "reason": "guard says look"}


def test_guard_down_current_leg_allows_without_overwrite(home, ls_server):
    write_leg(home, pid=os.getpid(), agy_pid=4242, ls=ls_server)
    out = pre.decide(run_payload(), 4242, str(home / "no-engine"))
    assert out["decision"] == "allow" and "overwrite" not in out


def test_guard_down_no_leg_allows_without_rewrite(home):
    out = pre.decide(run_payload(), 4242, str(home / "no-engine"))
    assert out["decision"] == "allow" and "overwrite" not in out


def test_guard_runs_for_non_run_command_tools(home, monkeypatch):
    deny = {"decision": "deny", "reason": "no"}
    stub_guard(monkeypatch, deny)
    assert pre.decide(run_payload(name="write_file"), 4242) == deny


@pytest.mark.parametrize("tool", ["run_command", "write_file"])
@pytest.mark.parametrize("answer", [{"decision": "allow"}, {"decision": "allow", "reason": "ok"}])
def test_guard_allow_answer_stays_allow_and_never_becomes_ask(home, monkeypatch, tool, answer):
    stub_guard(monkeypatch, answer)
    assert pre.decide(run_payload(name=tool), 4242) == answer


def test_unloadable_guard_fails_open_to_allow(home, monkeypatch):
    monkeypatch.setattr(pre, "load_sibling", lambda name: 1 / 0)
    assert_fail_open(pre.run_guard("{}", None))


def test_malformed_guard_answer_fails_open_to_allow(home, monkeypatch):
    class Guard:
        answers = iter([{"reason": "no decision"}, {"decision": 7}, "text"])

        def guard(self, host, raw, root):
            return next(self.answers), "engine"

    monkeypatch.setattr(pre, "load_sibling", lambda name: Guard())
    for _ in range(3):
        assert_fail_open(pre.run_guard("{}", None))


def test_guard_ask_stays_ask_and_allow_only_comes_from_no_verdict_or_peer_reply(home, monkeypatch):
    for guard_answer in ({"decision": "ask"}, {"decision": "ask", "reason": "r"}):
        stub_guard(monkeypatch, guard_answer)
        for payload in (run_payload(), run_payload(name="read_file"), {}):
            out = pre.decide(payload, 4242)
            assert out["decision"] == "ask" and "force_ask" not in json.dumps(out)
        assert_fail_open(pre.decide([], 4242))


SEND = str(pre.SEND_SCRIPT)
PY = sys.executable


def test_exact_peer_reply_is_allowed_without_rewrite(home, ls_server, monkeypatch):
    write_leg(home, pid=os.getpid(), agy_pid=4242, ls=ls_server)
    stub_guard(monkeypatch, {"decision": "ask"})
    for cmd in (f"{PY} {SEND} --to coordinator-content-repo-ea 'Reviewed: two issues (a), (b)'", f"{PY} {SEND} --list"):
        out = pre.decide(run_payload(cmd=cmd), 4242)
        assert out["decision"] == "allow" and "overwrite" not in out


@pytest.mark.parametrize("guard_answer", [{"decision": "ask"}, {"decision": "allow"}])
@pytest.mark.parametrize("pending", [False, True])
def test_exact_peer_reply_with_missing_or_pending_leg_allows_without_rewrite(
    home, ls_server, monkeypatch, guard_answer, pending
):
    if pending:
        write_leg(home, pid=os.getpid(), agy_pid=4242, ls=ls_server)
        path = home / "unimatrix" / "agy-legs" / f"{CONV}.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), mode="pending")))
    stub_guard(monkeypatch, guard_answer)
    out = pre.decide(run_payload(cmd=f"{PY} {SEND} --to peer hi"), 4242)
    assert out == {"decision": "allow"}


@pytest.mark.parametrize("tmpl", [
    "{PY} {SEND}x --to a hi",
    "{PY} /elsewhere/unimatrix-send.py --to a hi",
    "other-python {SEND} --to a hi",
    "{SEND} --to a hi",
    "echo hi; {PY} {SEND} --to a hi",
    "{PY} {SEND} --to a hi; rm -rf x",
    "{PY} {SEND} --to a hi && id",
    "{PY} {SEND} --to a hi | cat",
    "{PY} {SEND} --to a hi > /tmp/f",
    "{PY} {SEND} --to a $(id)",
    "{PY} {SEND} --to a `id`",
    "FOO=1 {PY} {SEND} --to a hi",
    "x {PY} {SEND} --to a hi",
    "{PY}",
    "{PY} {SEND} --to a 'unterminated",
])
def test_non_exact_send_commands_keep_ask(home, monkeypatch, tmpl):
    stub_guard(monkeypatch, {"decision": "ask"})
    out = pre.decide(run_payload(cmd=tmpl.format(PY=PY, SEND=SEND)), 4242)
    assert out["decision"] == "ask"


def test_peer_reply_allow_needs_run_command_and_yields_to_guard_deny(home, monkeypatch):
    cmd = f"{PY} {SEND} --to a hi"
    stub_guard(monkeypatch, {"decision": "ask"})
    assert pre.decide(run_payload(name="write_file", cmd=cmd), 4242)["decision"] == "ask"
    deny = {"decision": "deny", "reason": "blocked"}
    stub_guard(monkeypatch, deny)
    assert pre.decide(run_payload(cmd=cmd), 4242) == deny


def test_engine_root_argument_reaches_the_guard(home, monkeypatch, capsys):
    seen = stub_guard(monkeypatch, {"decision": "ask"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload(name="read_file"))))
    assert pre.main(["--engine-root", str(home)]) == 0
    assert seen[0][1] == str(home) and json.loads(capsys.readouterr().out)["decision"] == "ask"


def _register_engine(home, engine):
    (home / "machine-local").mkdir(exist_ok=True)
    (home / "machine-local" / "registry.local.toml").write_text(f'"repos.agent_klabauter" = "{engine.as_posix()}"\n')


def test_engine_root_arg_follows_the_registry_when_the_stated_root_is_gone_or_absent(home, tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    engine = tmp_path / "engine"
    engine.mkdir()
    _register_engine(home, engine)
    assert pre.engine_root_arg(["--engine-root", str(tmp_path / "removed")]) == str(engine)
    assert pre.engine_root_arg([]) == str(engine)
    assert pre.engine_root_arg(["--engine-root", str(home)]) == str(home)


def test_engine_root_arg_keeps_the_stated_value_when_nothing_resolves(home, monkeypatch):
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    assert pre.engine_root_arg([]) is None
    assert pre.engine_root_arg(["--engine-root", "/removed"]) == "/removed"


def test_settings_home_unset_comes_from_the_installed_location(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    installed = tmp_path / "moved-settings"
    (installed / "machine-local").mkdir(parents=True)
    monkeypatch.setattr(pre, "__file__", str(installed / "unimatrix" / "unimatrix-agy-hook-pretool.py"))
    assert pre.settings_home() == installed


def test_entry_point_with_missing_engine_root_allows_without_rewrite(home):
    r = subprocess.run([sys.executable, str(PRETOOL), "--engine-root", str(home / "none")],
                       input=json.dumps(run_payload()), capture_output=True, text=True,
                       env=dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home)))
    out = json.loads(r.stdout)
    reap_leg(home)
    assert r.returncode == 0 and out["decision"] == "allow"
    assert "overwrite" not in out


def _terminate(pid):
    """End a pid the test's hook subprocess started; it left the test's process tree, so os.kill would trip the suite's foreign-kill tripwire."""
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if h:
            k32.TerminateProcess(h, 1)
            k32.CloseHandle(h)
        return
    os.kill(pid, signal.SIGTERM)


def reap_leg(home):
    """Terminate the leg the hook process started under `home` (nt only); no record is a no-op."""
    try:
        pid = int(json.loads((home / "unimatrix" / "agy-legs" / f"{CONV}.json").read_text())["pid"])
        _terminate(pid)
    except (OSError, ValueError, KeyError):
        pass


def hook(stdin, home):
    return subprocess.run([sys.executable, str(PRETOOL)], input=stdin, capture_output=True, text=True,
                          env=dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home)))


@pytest.mark.parametrize("stdin", ["", "not json", "{}", "[]", json.dumps(run_payload(name="read_file"))])
def test_entry_point_always_emits_one_decision_and_exits_zero(home, stdin):
    r = hook(stdin, home)
    assert r.returncode == 0
    assert json.loads(r.stdout)["decision"] == "allow"


@pytest.mark.parametrize("stdin", ["", "not json", "[]"])
def test_entry_point_with_no_verdict_input_names_the_guard_did_not_run(home, stdin):
    r = hook(stdin, home)
    assert r.returncode == 0
    assert_fail_open(json.loads(r.stdout))


def test_entry_point_stays_under_the_process_time_bar(home, monkeypatch, capsys):
    import time
    stub_guard(monkeypatch, {"decision": "allow"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload(name="read_file"))))
    t0 = time.process_time()
    assert pre.main() == 0
    assert time.process_time() - t0 < 0.5
    assert json.loads(capsys.readouterr().out)["decision"] == "allow"


def test_internal_exception_still_emits_decision(home, monkeypatch, capsys):
    monkeypatch.setattr(pre, "decide", lambda *a: 1 / 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    assert pre.main() == 0
    assert_fail_open(json.loads(capsys.readouterr().out))


def test_missing_worker_output_fails_open(home, monkeypatch, capsys):
    monkeypatch.setattr(pre, "_answer", lambda argv, result: None)
    assert pre.main([]) == 0
    assert_fail_open(json.loads(capsys.readouterr().out))


def test_unrunnable_guard_through_main_fails_open(home, monkeypatch, capsys):
    monkeypatch.setattr(pre, "load_sibling", lambda name: 1 / 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    assert pre.main() == 0
    assert_fail_open(json.loads(capsys.readouterr().out))


def test_guard_deny_and_ask_survive_through_main_unchanged(home, monkeypatch, capsys):
    stub_guard(monkeypatch, {"decision": "deny", "reason": "blocked"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    assert pre.main() == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "deny", "reason": "blocked"}
    stub_guard(monkeypatch, {"decision": "ask"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    assert pre.main() == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


@pytest.mark.parametrize("tmpl,expected", [
    ('"{PY}" "{SEND}" --to a "Reviewed: two issues (a), (b); 100% done"', False),
    ('"{PY}" "{SEND}" --to a "Reviewed: two issues (a), (b); done"', True),
    ("\"{PY}\" \"{SEND}\" --to a 'x (y) ; z'", True),
    ("\"{PY}\" \"{SEND}\" --to a hi; id", False),
    ("\"{PY}\" \"{SEND}\" --to a (id)", False),
    ("\"{PY}\" \"{SEND}\" --to a hi | cat", False),
    ("\"{PY}\" \"{SEND}\" --to a 'unterminated", False),
    ("\"{PY}\" /elsewhere/unimatrix-send.py --to a hi", False),
    ("\"{PY}\" \"{SEND}\"", True),
])
def test_windows_peer_reply_is_quote_aware(monkeypatch, tmpl, expected):
    as_windows(monkeypatch, pre)
    cmd = tmpl.format(PY=PY, SEND=SEND)
    assert pre.is_peer_reply(run_payload(cmd=cmd)) is expected


def test_scripts_hardcode_no_home_path():
    for name in ("unimatrix-agy-hook-pretool.py", "unimatrix-agy-hook-launch.py"):
        assert "/Users/" not in (BIN / name).read_text()


# --- launcher -------------------------------------------------------------------------------

class FakeProc:
    pid = 31337

    def poll(self):
        return None


@pytest.fixture(autouse=True)
def em_conversation_store(tmp_path_factory, monkeypatch):
    """agy's store proves CONV a top-level conversation (first gen_metadata row, no parent_cascade_id)."""
    import sqlite3
    root = tmp_path_factory.mktemp("agy-conversations")
    con = sqlite3.connect(root / f"{CONV}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"\x0a\x03model",))
    con.commit()
    con.close()
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(root))


@pytest.fixture
def agy_env(monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:5555")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok")


def record_path(home):
    return home / "unimatrix" / "agy-legs" / f"{CONV}.json"


def test_launcher_starts_leg_detached_and_writes_record(home, agy_env, monkeypatch):
    calls = []
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)) or FakeProc())
    assert launch.main(["--conversation", CONV, "--agy-pid", "99"]) == 0
    cmd, kw = calls[0]
    assert cmd[1] == str(BIN / "unimatrix-agy-leg.py")
    if os.name == "nt":
        assert kw["creationflags"] & getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        assert kw["start_new_session"] is True
    assert kw["env"]["ANTIGRAVITY_CONVERSATION_ID"] == CONV
    rec = json.loads(record_path(home).read_text())
    assert (rec["pid"], rec["agy_pid"], rec["ls_address"], rec["conversation"]) == (31337, 99, "localhost:5555", CONV)
    assert rec["endpoint"]
    assert "tok" not in record_path(home).read_text()


def test_launcher_reads_json_stdin_when_no_args(home, agy_env, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV, "agyPid": 5})))
    launch.main([])
    assert json.loads(record_path(home).read_text())["agy_pid"] == 5


def test_launcher_windows_detaches_by_creationflags(monkeypatch):
    as_windows(monkeypatch, launch)
    monkeypatch.setattr(launch.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(launch.subprocess, "DETACHED_PROCESS", 0x8, raising=False)
    monkeypatch.setattr(launch.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    kw = launch.detach_kwargs()
    assert kw == {"creationflags": 0x200 | 0x08000000}


def test_launcher_without_token_registers_owner_without_a_leg_process(home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "")
    calls = []
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)) or FakeProc())
    assert launch.main(["--conversation", CONV, "--agy-pid", str(os.getpid())]) == 0
    rec = json.loads(record_path(home).read_text())
    assert rec["mode"] == "pending" and rec["spooled"] and rec["agy_proc_start"]
    assert "pid" not in rec and "endpoint" not in rec and calls == []


def test_launcher_with_token_and_ls_records_live_mode(home, agy_env, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    launch.main(["--conversation", CONV, "--agy-pid", "1"])
    assert json.loads(record_path(home).read_text())["mode"] == "live"


def test_pending_start_keeps_a_pending_leg_of_the_same_agy(home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    record_path(home).parent.mkdir(parents=True)
    record_path(home).write_text(json.dumps(
        {"pid": os.getpid(), "conversation": CONV, "endpoint": "e", "ls_address": None, "agy_pid": 9, "mode": "pending"}))
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("restarted a pending leg"))
    launch.main(["--conversation", CONV, "--agy-pid", "9"])


def test_live_start_replaces_pending_leg_with_the_same_ls(home, agy_env, monkeypatch):
    record_path(home).parent.mkdir(parents=True)
    record_path(home).write_text(json.dumps(
        {"pid": os.getpid(), "procStart": launch.load_sibling("unimatrix-roster").proc_start(os.getpid()),
         "conversation": CONV, "endpoint": "e", "ls_address": "localhost:5555", "agy_pid": 1,
         "mode": "pending"}))
    killed = []
    monkeypatch.setattr(launch.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    roster = launch.load_sibling("unimatrix-roster")
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    monkeypatch.setattr(launch, "load_sibling", lambda name: roster)
    launch.main(["--conversation", CONV, "--agy-pid", "1"])
    assert (os.getpid(), signal.SIGTERM) in killed
    rec = json.loads(record_path(home).read_text())
    assert (rec["pid"], rec["mode"]) == (31337, "live")


def test_pending_start_never_downgrades_a_live_leg_of_the_same_agy(home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    record_path(home).parent.mkdir(parents=True)
    record_path(home).write_text(json.dumps(
        {"pid": os.getpid(), "conversation": CONV, "endpoint": "e", "ls_address": "localhost:5555", "agy_pid": 9}))
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("downgraded a live leg"))
    launch.main(["--conversation", CONV, "--agy-pid", "9"])
    assert "mode" not in json.loads(record_path(home).read_text())


def test_launcher_rejects_unsafe_conversation_id(home, agy_env, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("started a leg"))
    launch.main(["--conversation", "../evil"])
    assert not (home / "unimatrix" / "evil.json").exists()


def test_launcher_current_leg_only_restamps_agy_pid(home, agy_env, monkeypatch):
    d = record_path(home).parent
    d.mkdir(parents=True)
    record_path(home).write_text(json.dumps(
        {"pid": os.getpid(), "conversation": CONV, "endpoint": "e", "ls_address": "localhost:5555", "agy_pid": None}))
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("restarted a current leg"))
    launch.main(["--conversation", CONV, "--agy-pid", "2"])
    assert json.loads(record_path(home).read_text())["agy_pid"] == 2


def test_launcher_stale_leg_is_terminated_and_replaced(home, agy_env, monkeypatch):
    d = record_path(home).parent
    d.mkdir(parents=True)
    record_path(home).write_text(json.dumps(
        {"pid": os.getpid(), "procStart": launch.load_sibling("unimatrix-roster").proc_start(os.getpid()),
         "conversation": CONV, "endpoint": "e", "ls_address": "localhost:1111", "agy_pid": 3}))
    killed = []
    monkeypatch.setattr(launch.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    roster = launch.load_sibling("unimatrix-roster")
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    monkeypatch.setattr(launch, "load_sibling", lambda name: roster)
    launch.main(["--conversation", CONV, "--agy-pid", "3"])
    assert (os.getpid(), signal.SIGTERM) in killed
    rec = json.loads(record_path(home).read_text())
    assert (rec["pid"], rec["ls_address"], rec["agy_pid"]) == (31337, "localhost:5555", 3)


def test_launcher_swallows_internal_errors(home, agy_env, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: 1 / 0)
    assert launch.main(["--conversation", CONV]) == 0


# --- SessionStart hook ----------------------------------------------------------------------

sess = load("unimatrix-agy-hook-sessionstart")


@pytest.fixture(autouse=True, scope="module")
def _sessionstart_refresh_never_writes_the_checkout(tmp_path_factory):
    # trap: sess.HERE is this checkout's bin/; sess.main() refreshes it from the resolved engine
    # (a mirror's conftest exports COORDINATOR_ENGINE_ROOT), rewriting every tracked bin/ file.
    scratch = tmp_path_factory.mktemp("sessionstart-vendored")
    real = sess._refresh_vendored
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sess, "_refresh_vendored", lambda here, root: real(scratch if Path(here).resolve() == BIN else here, root))
        yield


def test_sessionstart_main_under_test_leaves_the_checkout_bin_untouched(tmp_path, monkeypatch):
    target = BIN / "unimatrix-agy-hook-launch.py"
    before = target.read_bytes()
    eng_bin = tmp_path / "engine" / "coordinator" / "bin"
    eng_bin.mkdir(parents=True)
    (eng_bin / target.name).write_bytes(b"engine copy")
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    try:
        assert sess.main(["--engine-root", str(tmp_path / "engine")]) == 0
        assert target.read_bytes() == before
    finally:
        target.write_bytes(before)


@pytest.mark.usefixtures("proved_root")
def test_sessionstart_spawns_leg_with_conversation_id_and_notes_visibly(home, agy_env, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)) or FakeProc())
    out = sess.reply(sess.register({"conversationId": CONV}, 77))
    assert calls and calls[0][1]["env"]["ANTIGRAVITY_CONVERSATION_ID"] == CONV
    rec = json.loads(record_path(home).read_text())
    assert (rec["conversation"], rec["agy_pid"], rec["pid"]) == (CONV, 77, 31337)
    msg = out["injectSteps"][0]["systemMessage"]
    assert msg == {"systemMessage": sess.NOTE}  # no metadata: agy panics on it at SessionStart


@pytest.fixture
def config_home(home, monkeypatch):
    """A fake user home whose ~/.gemini is the agy config home; returns that config dir."""
    fake = home / "fakehome"
    cfg = fake / ".gemini" / "config"
    cfg.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    return cfg


@pytest.mark.usefixtures("proved_root")
def test_register_with_an_agy_1_5_17_payload_records_the_launch_dir_not_the_config_home(home, config_home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc())
    launch_dir = home / "work" / "repo"
    launch_dir.mkdir(parents=True)
    # agy 1.5.17: cwd is its config dir, the hook process runs there, and the launch dir is only the workspace path
    payload = {"conversationId": CONV, "cwd": str(config_home), "workspacePaths": [str(launch_dir)]}
    monkeypatch.chdir(config_home)
    sess.register(payload, os.getpid())
    assert json.loads(record_path(home).read_text())["cwd"] == str(launch_dir)


@pytest.mark.usefixtures("proved_root")
def test_pending_start_with_only_config_home_candidates_stores_no_cwd(home, config_home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    monkeypatch.chdir(config_home)
    sess.register({"conversationId": CONV, "cwd": str(config_home / "sub")}, os.getpid())
    assert json.loads(record_path(home).read_text())["cwd"] is None


def test_a_restart_keeps_the_recorded_launch_dir_when_the_new_request_has_only_the_config_home(home, config_home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    monkeypatch.chdir(config_home)
    record_path(home).parent.mkdir(parents=True)
    record_path(home).write_text(json.dumps({"pid": 4294967, "conversation": CONV, "endpoint": "e", "ls_address": None,
                                              "agy_pid": 9, "mode": "pending", "cwd": str(home)}))
    launch.start({"conversationId": CONV, "agyPid": 9, "cwd": str(config_home)}, launch.load_sibling("unimatrix-roster"),
                 record_path(home).parent)
    assert json.loads(record_path(home).read_text())["cwd"] == str(home)


def test_a_config_home_cwd_already_on_a_current_record_is_replaced_by_the_launch_dir(home, config_home, agy_env, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("restarted a current leg"))
    record_path(home).parent.mkdir(parents=True)
    record_path(home).write_text(json.dumps({"pid": os.getpid(), "conversation": CONV, "endpoint": "e",
                                              "ls_address": "localhost:5555", "agy_pid": 9, "mode": "live", "cwd": str(config_home)}))
    launch.start({"conversationId": CONV, "agyPid": 9, "cwd": str(home)}, launch.load_sibling("unimatrix-roster"),
                 record_path(home).parent)
    assert json.loads(record_path(home).read_text())["cwd"] == str(home)


@pytest.mark.usefixtures("proved_root")
def test_sessionstart_with_only_conversation_id_registers_a_pending_leg(home, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc())
    out = sess.reply(sess.register({"conversationId": CONV}, os.getpid()))
    rec = json.loads(record_path(home).read_text())
    # The LS address comes only from the sidecar's ANTIGRAVITY_LS_ADDRESS; no port is guessed.
    assert rec["mode"] == "pending" and rec["agy_pid"] == os.getpid() and rec["agy_proc_start"]
    assert "pid" not in rec and "endpoint" not in rec
    assert out["injectSteps"][0]["systemMessage"] == {"systemMessage": sess.NOTE}


def _main_texts(monkeypatch, capsys, payload):
    monkeypatch.setattr(sess.json, "load", lambda f: payload)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc())
    monkeypatch.setattr(sess, "_repo_claude_md", lambda cwd: None)
    assert sess.main() == 0
    return [s["systemMessage"]["systemMessage"] for s in json.loads(capsys.readouterr().out).get("injectSteps", [])]


@pytest.mark.usefixtures("proved_root")
def test_sessionstart_with_a_pending_leg_adds_no_first_action_note(home, monkeypatch, capsys):
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(pre, "agy_ancestor_pid", os.getpid)
    loader = sess.load_sibling
    monkeypatch.setattr(sess, "load_sibling", lambda n: pre if n == "unimatrix-agy-hook-pretool" else loader(n))
    texts = _main_texts(monkeypatch, capsys, {"conversationId": CONV})
    assert json.loads(record_path(home).read_text())["mode"] == "pending"
    assert texts == [sess.NOTE]


@pytest.mark.usefixtures("proved_root")
def test_sessionstart_with_a_live_leg_gives_only_the_registration_note(home, agy_env, monkeypatch, capsys):
    monkeypatch.setattr(pre, "agy_ancestor_pid", os.getpid)
    loader = sess.load_sibling
    monkeypatch.setattr(sess, "load_sibling", lambda n: pre if n == "unimatrix-agy-hook-pretool" else loader(n))
    texts = _main_texts(monkeypatch, capsys, {"conversationId": CONV})
    assert json.loads(record_path(home).read_text()).get("mode", "live") == "live"
    assert texts == [sess.NOTE]


def test_sessionstart_unregistered_gives_no_note(home, monkeypatch, capsys):
    monkeypatch.setattr(sess, "register", lambda *a: False)
    assert _main_texts(monkeypatch, capsys, {}) == []


def _vendor_pair(tmp_path):
    here, eng = tmp_path / "vendored", tmp_path / "engine"
    (eng / "coordinator" / "bin" / "lib").mkdir(parents=True)
    (here / "lib").mkdir(parents=True)
    return here, eng, eng / "coordinator" / "bin"


def test_refresh_replaces_stale_pretool_and_nested_siblings(tmp_path):
    here, eng, src = _vendor_pair(tmp_path)
    for rel in ("unimatrix-agy-hook-pretool.py", "unimatrix-host-guard.py", "lib/helper.py"):
        (src / rel).write_bytes(b"new " + rel.encode())
        (here / rel).write_bytes(b"stale")
    assert sess._refresh_vendored(here, eng) == 3
    for rel in ("unimatrix-agy-hook-pretool.py", "unimatrix-host-guard.py", "lib/helper.py"):
        assert (here / rel).read_bytes() == (src / rel).read_bytes()
    assert not [p for p in here.rglob("*") if p.name.endswith(".refresh")]


def test_refresh_never_writes_a_source_checkout(tmp_path):
    """2026-12-22: a run of this hook from a checkout replaced 694 source files with the installed engine's copies."""
    _here, eng, src = _vendor_pair(tmp_path)
    checkout = tmp_path / "checkout"
    here = checkout / "coordinator" / "bin"
    here.mkdir(parents=True)
    (checkout / "coordinator_core").mkdir()
    (src / "a.py").write_bytes(b"engine")
    (here / "a.py").write_bytes(b"uncommitted source")
    assert sess._refresh_vendored(here, eng) == 0
    assert (here / "a.py").read_bytes() == b"uncommitted source"


def test_refresh_leaves_identical_copy_and_engineless_file_untouched(tmp_path):
    here, eng, src = _vendor_pair(tmp_path)
    (src / "same.py").write_bytes(b"same")
    (here / "same.py").write_bytes(b"same")
    os.utime(here / "same.py", (1_000_000, 1_000_000))
    (here / "local-only.py").write_bytes(b"mine")
    (here / "__pycache__").mkdir()
    (here / "__pycache__" / "x.pyc").write_bytes(b"c")
    (src / "__pycache__").mkdir()
    (src / "__pycache__" / "x.pyc").write_bytes(b"other")
    assert sess._refresh_vendored(here, eng) == 0
    assert (here / "same.py").stat().st_mtime == 1_000_000
    assert (here / "local-only.py").read_bytes() == b"mine"
    assert (here / "__pycache__" / "x.pyc").read_bytes() == b"c"
    assert not (here / "missing-in-vendor.py").exists()


@pytest.mark.parametrize("root", [None, "", "tmpdir-missing"])
def test_refresh_without_usable_engine_root_is_a_noop(tmp_path, root):
    here = tmp_path / "vendored"
    here.mkdir()
    (here / "a.py").write_bytes(b"keep")
    arg = str(tmp_path / "absent") if root == "tmpdir-missing" else root
    assert sess._refresh_vendored(here, arg) == 0
    assert (here / "a.py").read_bytes() == b"keep"


def test_refresh_swaps_by_os_replace_so_a_reader_never_sees_partial(tmp_path, monkeypatch):
    here, eng, src = _vendor_pair(tmp_path)
    (src / "a.py").write_bytes(b"NEW-CONTENT")
    (here / "a.py").write_bytes(b"old")
    seen = []
    real = os.replace

    def spy(s, d):
        seen.append((Path(s).read_bytes(), Path(d).read_bytes(), Path(s).parent == Path(d).parent))
        return real(s, d)

    monkeypatch.setattr(sess.os, "replace", spy)
    assert sess._refresh_vendored(here, eng) == 1
    assert seen == [(b"NEW-CONTENT", b"old", True)]


def test_refresh_failure_keeps_stdout_clean_names_stderr_and_removes_the_temp(tmp_path, monkeypatch, capsys):
    here, eng, src = _vendor_pair(tmp_path)
    (src / "a.py").write_bytes(b"new")
    (here / "a.py").write_bytes(b"old")
    monkeypatch.setattr(sess.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("busy")))
    assert sess._refresh_vendored(here, eng) == 0
    assert (here / "a.py").read_bytes() == b"old"
    assert [p.name for p in here.iterdir()] == ["a.py", "lib"]
    cap = capsys.readouterr()
    assert cap.out == "" and "a.py" in cap.err and "busy" in cap.err


def test_refresh_over_the_real_vendored_tree_stays_inside_the_process_time_bar(tmp_path):
    install = load("unimatrix-install")
    here = tmp_path / "vendored"
    install.install_scripts(BIN, here)
    engine_root = BIN.parents[1]
    assert any(here.rglob("*.py"))
    start = time.process_time()
    assert sess._refresh_vendored(here, engine_root) == 0
    assert time.process_time() - start < 0.5


def test_main_with_engine_root_refreshes_before_registering(tmp_path, monkeypatch, capsys):
    here, eng, src = _vendor_pair(tmp_path)
    (src / "a.py").write_bytes(b"new")
    (here / "a.py").write_bytes(b"old")
    monkeypatch.setattr(sess, "HERE", here)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert sess.main(["--engine-root", str(eng)]) == 0
    assert (here / "a.py").read_bytes() == b"new"


@pytest.mark.parametrize("store_state", ["missing", "no-table", "empty", "corrupt"])
@pytest.mark.parametrize("flag", ["0", "false"])
def test_first_sessionstart_refreshes_and_injects_without_root_proof(home, monkeypatch, capsys, store_state, flag):
    here, eng, src = _vendor_pair(home)
    (src / "a.py").write_bytes(b"new")
    (here / "a.py").write_bytes(b"old")
    repo = home / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("First session standing instructions", encoding="utf-8")
    store = home / "store"
    store.mkdir()
    db_path = store / f"{CONV}.db"
    if store_state == "corrupt":
        db_path.write_bytes(b"not a database")
    elif store_state != "missing":
        with sqlite3.connect(db_path) as db:
            if store_state == "empty":
                db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
            else:
                db.execute("CREATE TABLE other (idx INTEGER)")
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", flag)
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "grant")
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(home / "app"))
    monkeypatch.setattr(sess, "HERE", here)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV, "cwd": str(repo)})))
    assert sess.main(["--engine-root", str(eng)]) == 0
    texts = [s["systemMessage"]["systemMessage"] for s in json.loads(capsys.readouterr().out).get("injectSteps", [])]
    assert any("First session standing instructions" in text for text in texts)
    assert not any("Worker mode:" in text or sess.HEADLESS_EM_NOTE in text or sess.NOTE in text for text in texts)
    assert (here / "a.py").read_bytes() == b"new"
    assert not record_path(home).exists()


def test_evidence_read_failure_still_delivers_guidance_without_enrolling(home, monkeypatch, capsys):
    from _unimatrix import session_role

    def unavailable(*args, **kwargs):
        raise OSError("role evidence unavailable")

    monkeypatch.setattr(session_role, "evidence_for", unavailable)
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "grant")
    (home / "AGENTS.md").write_text("First session rules", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV, "cwd": str(home)})))
    assert sess.main(["--engine-root", str(BIN.parents[1])]) == 0
    notes = json.loads(capsys.readouterr().out)["injectSteps"]
    assert len(notes) == 1 and "First session rules" in notes[0]["systemMessage"]["systemMessage"]
    assert not record_path(home).exists()


def test_explicit_child_suppresses_guidance_even_when_store_evidence_fails(home, monkeypatch, capsys):
    from _unimatrix import session_role

    def unavailable(*args, **kwargs):
        raise OSError("role evidence unavailable")

    monkeypatch.setattr(session_role, "evidence_for", unavailable)
    monkeypatch.setattr(sess, "_refresh_vendored", lambda *a: pytest.fail("child refreshed vendored files"))
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "grant")
    (home / "AGENTS.md").write_text("First session rules", encoding="utf-8")
    payload = {"conversationId": CONV, "cwd": str(home), "agentId": "child"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert sess.main(["--engine-root", str(BIN.parents[1])]) == 0
    notes = json.loads(capsys.readouterr().out)["injectSteps"]
    assert len(notes) == 1 and "Worker mode:" in notes[0]["systemMessage"]["systemMessage"]
    assert not record_path(home).exists()


def test_stashed_pretool_advisories_are_injected_once_at_preinvocation(home, capsys, monkeypatch):
    from coordinator_core.host_hooks.agy_adapter import AgyAdapter, advisory_dir
    adapter = AgyAdapter()
    ev = adapter.adapt_event({"conversationId": CONV, "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}})
    adapter.render(ev, {"decision": "ask", "reason": "nag one"})
    adapter.render(ev, {"decision": "ask", "reason": "nag one"})
    adapter.render(ev, {"decision": "ask", "reason": "nag two"})
    assert advisory_dir() == pre.advisory_dir()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV, "hookEventName": "PreInvocation"})))
    assert pre.main(["--event", "PreInvocation"]) == 0
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    assert [s["systemMessage"]["systemMessage"] for s in steps] == ["nag one", "nag two"]
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    assert pre.main(["--event", "PreInvocation"]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_sender_re_matches_the_live_peer_header_and_reply_target_skips_workflow_notices():
    assert pre.SENDER_RE.match("[from doe-b9 on machine-a · abc]\nhi").group(1) == "doe-b9"
    assert pre.reply_target(None, "[from doe-b9 on machine-a · abc]\nhi") == "doe-b9"
    assert pre.reply_target(None, "[from workflow.fire on Mac] halted") is None
    assert pre.reply_target("workflow.fire", "halted") is None
    assert pre.reply_target(None, "[from workflow.fire (unknown) via bridge]\nhalted") is None


def test_preinvocation_never_delivers_another_conversations_advisory_or_fails_on_bad_stdin(home, capsys, monkeypatch):
    from coordinator_core.host_hooks.agy_adapter import stash_advisory
    stash_advisory("other-conv", "theirs")
    for raw in (json.dumps({"conversationId": CONV}), "not json", json.dumps({"conversationId": "../x"})):
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert pre.main(["--event", "PreInvocation"]) == 0
        assert json.loads(capsys.readouterr().out) == {}
    assert list((pre.advisory_dir() / "other-conv").glob("*.txt"))


def _write_pending_leg(home, messages, mode="pending"):
    d = home / "unimatrix" / "agy-legs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{CONV}.json").write_text(json.dumps({"pid": 1, "conversation": CONV, "mode": mode}))
    (d / f"{CONV}.queue.jsonl").write_text("".join(json.dumps({"text": m}) + "\n" for m in messages))
    return d


def _preinvocation(monkeypatch, capsys, conv=CONV):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": conv})))
    assert pre.main(["--event", "PreInvocation"]) == 0
    return json.loads(capsys.readouterr().out)


def test_pending_leg_spool_is_injected_once_with_the_sender_reply_command(home, capsys, monkeypatch):
    d = _write_pending_leg(home, ["[from doe-b9 on machine-a · abc]\nhello", "[from 2d on machine-a · def]\nsecond"])
    steps = _preinvocation(monkeypatch, capsys)["injectSteps"]
    texts = [s["systemMessage"]["systemMessage"] for s in steps]
    assert len(texts) == 2 and "hello" in texts[0] and "second" in texts[1]
    assert "--to doe-b9" in texts[0] and str(pre.SEND_SCRIPT) in texts[0] and "--to 2d" in texts[1]
    assert not list(d.glob(f"{CONV}.queue.claimed.*"))
    assert (d / f"{CONV}.queue.jsonl").read_text() == ""  # fresh empty spool: an enqueue racing the claim reopens onto it
    assert _preinvocation(monkeypatch, capsys) == {}


def test_tool_hooks_leave_the_spool_for_the_next_preinvocation_and_every_hook_logs_its_event(home, capsys, monkeypatch):
    d = _write_pending_leg(home, ["[from a on h · 1]\nx"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    assert pre.main(["--event", "PostToolUse"]) == 0
    assert json.loads(capsys.readouterr().out) == {}
    monkeypatch.setattr(pre, "decide", lambda *a, **k: dict(pre.PASS))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    assert pre.main([]) == 0
    capsys.readouterr()
    assert (d / f"{CONV}.queue.jsonl").read_text() != ""
    assert len(_preinvocation(monkeypatch, capsys)["injectSteps"]) == 1
    events = [line.split()[2] for line in (d / f"{CONV}.log").read_text().splitlines()]
    assert events == ["PostToolUse", "PreToolUse", "PreInvocation", "drain"]


def test_pretool_replaces_an_oversized_legacy_log(home, monkeypatch, capsys):
    directory = home / "unimatrix" / "agy-legs"
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / f"{CONV}.log"
    log.write_bytes(b"x" * (1024 * 1024 + 1))
    monkeypatch.setattr(pre, "decide", lambda *a, **k: dict(pre.PASS))
    for _ in range(3):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
        assert pre.main([]) == 0
        assert json.loads(capsys.readouterr().out)["decision"] == "allow"
    assert log.stat().st_size <= 1024 * 1024
    assert log.read_bytes().count(b"hook PreToolUse\n") == 3


def test_live_leg_spool_is_left_to_the_leg(home, capsys, monkeypatch):
    d = _write_pending_leg(home, ["[from a on h · 1]\nx"], mode="live")
    assert _preinvocation(monkeypatch, capsys) == {}
    assert (d / f"{CONV}.queue.jsonl").read_text() != ""


def test_a_claim_left_by_a_crash_is_emitted_once_when_stale_and_not_while_fresh(home, capsys, monkeypatch):
    d = _write_pending_leg(home, [])
    claim = d / f"{CONV}.queue.claimed.1-1.jsonl"
    claim.write_text(json.dumps({"text": "[from a on h · 1]\nlost"}) + "\n")
    born = claim.stat().st_mtime
    now = [born + 1]

    class _Clock:
        """The hook's clock, injected so the claim's age never depends on process-wide time state."""
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def time():
            return now[0]

    monkeypatch.setattr(pre, "time", _Clock())
    assert _preinvocation(monkeypatch, capsys) == {}  # fresh: another hook may still be emitting it
    now[0] = born + pre.CLAIM_STALE_SECS + 5
    assert len(_preinvocation(monkeypatch, capsys)["injectSteps"]) == 1
    assert _preinvocation(monkeypatch, capsys) == {} and not list(d.glob(f"{CONV}.queue.claimed.*"))


def test_a_crash_before_the_claim_is_released_keeps_the_file(home, monkeypatch):
    d = _write_pending_leg(home, ["[from a on h · 1]\nx"])
    assert pre.pre_invocation_reply({"conversationId": CONV})["injectSteps"]
    assert list(d.glob(f"{CONV}.queue.claimed.*"))
    pre.release_claims()
    assert not list(d.glob(f"{CONV}.queue.claimed.*"))


def test_a_stale_claim_and_the_spool_claimed_in_one_clock_tick_both_survive(home, capsys, monkeypatch):
    d = _write_pending_leg(home, ["[from a on h · 2]\nfresh"])
    claim = d / f"{CONV}.queue.claimed.1-1.jsonl"
    claim.write_text(json.dumps({"text": "[from a on h · 1]\nlost"}) + "\n")
    born = claim.stat().st_mtime

    class _FrozenTick:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def time():
            return born + pre.CLAIM_STALE_SECS + 5

        @staticmethod
        def time_ns():
            return 7

    monkeypatch.setattr(pre, "time", _FrozenTick())
    texts = [s["systemMessage"]["systemMessage"] for s in _preinvocation(monkeypatch, capsys)["injectSteps"]]
    assert sorted(t.split("\n")[1] for t in texts) == ["fresh", "lost"]


@pytest.mark.parametrize("payload", [None, [], {}, {"conversationId": "../evil"}, {"conversationId": 5}])
def test_sessionstart_bad_payload_starts_nothing(home, agy_env, monkeypatch, payload):
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started a leg"))
    assert sess.register(payload, 1) is False


def test_sessionstart_internal_exception_still_emits_json(monkeypatch, capsys):
    monkeypatch.setattr(sess, "register", lambda *a: 1 / 0)
    monkeypatch.setattr(sess.json, "load", lambda f: {})
    assert sess.main() == 0
    assert json.loads(capsys.readouterr().out) == {"injectSteps": [{"systemMessage": {
        "systemMessage": "unimatrix: peer registration failed: division by zero"}}]}


def _worker_env():
    return load("unimatrix-codex-hook-sessionstart").worker_env_name()


def test_sessionstart_worker_marker_adds_pointer_step_even_unregistered(home, monkeypatch, capsys):
    monkeypatch.setenv(_worker_env(), "1")
    monkeypatch.setattr(sess, "register", lambda *a: False)
    monkeypatch.setattr(sess.json, "load", lambda f: {})
    assert sess.main() == 0
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    assert len(steps) == 1 and "worker-mode.md" in steps[0]["systemMessage"]["systemMessage"]


@pytest.mark.parametrize("marker,value", [
    ("COORDINATOR_AGENT_WORKER", "1"), ("COORDINATOR_AGENT_WORKER", " YES "),
    ("COORDINATOR_AGENT_WORKER", "TrUe"), ("COORDINATOR_PARENT_SESSION_ID", "parent"),
    ("COORDINATOR_AGENT_ROLE", "reviewer"), ("agentId", "child"), ("agent_id", "child"),
    ("parent_cascade_id", "native-store-parent")])
def test_worker_sessionstart_skips_doctrine_and_refresh_without_enrolling(home, monkeypatch, capsys, marker, value):
    import sqlite3
    from coordinator_core.host_hooks import agy_adapter

    for key in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "false")
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "grant")
    monkeypatch.setattr(sess, "_refresh_vendored", lambda *a: pytest.fail("child refreshed vendored files"))
    repo = home / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "CLAUDE.md").write_text("Worker standing instructions")
    payload = {"conversationId": CONV, "cwd": str(repo)}
    if marker.startswith("COORDINATOR_"):
        monkeypatch.setenv(marker, value)
    elif marker == "parent_cascade_id":
        monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(Path(agy_adapter.__file__).resolve().parents[2]))
        monkeypatch.setattr(agy_adapter, "conversations_dir", lambda: home)
        monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(home))
        with sqlite3.connect(home / f"{CONV}.db") as db:
            db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
            db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"parent_cascade_id",))
    else:
        payload[marker] = value
    real_load = sess.load_sibling
    def sibling(name):
        if name == "unimatrix-agy-hook-pretool":
            pytest.fail("worker reached the process ancestry probe")
        return real_load(name)
    monkeypatch.setattr(sess, "load_sibling", sibling)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("worker spawned a process"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert sess.main([]) == 0
    texts = [s["systemMessage"]["systemMessage"] for s in json.loads(capsys.readouterr().out).get("injectSteps", [])]
    assert not any("Worker standing instructions" in text for text in texts)
    assert sess.NOTE not in texts and sess.HEADLESS_EM_NOTE not in texts and not (home / "unimatrix").exists()
    if marker in ("COORDINATOR_AGENT_WORKER", "agentId", "agent_id"):
        assert any("coordinator/docs/wiki/non-claude-workers/worker-mode.md" in text for text in texts)


def test_root_sessionstart_enrolls_when_native_metadata_has_no_parent(home, monkeypatch, capsys):
    import sqlite3
    from coordinator_core.host_hooks import agy_adapter

    for key in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID", "ANTIGRAVITY_CSRF_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "em")
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "grant")
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(home))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(Path(agy_adapter.__file__).resolve().parents[2]))
    monkeypatch.setattr(agy_adapter, "conversations_dir", lambda: home)
    with sqlite3.connect(home / f"{CONV}.db") as db:
        db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"used_claude",))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: FakeProc())
    monkeypatch.setattr(pre, "agy_ancestor_pid", os.getpid)
    loader = sess.load_sibling
    monkeypatch.setattr(sess, "load_sibling", lambda n: pre if n == "unimatrix-agy-hook-pretool" else loader(n))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    assert sess.main([]) == 0
    notes = json.loads(capsys.readouterr().out)["injectSteps"]
    assert notes[0]["systemMessage"]["systemMessage"] == f"{sess.NOTE}\n{sess.HEADLESS_EM_NOTE}"
    assert json.loads(record_path(home).read_text())["conversation"] == CONV
    peers = json.loads((home / "unimatrix" / "peers.json").read_text())
    rows = peers["peers"] if isinstance(peers, dict) else peers
    assert [r["target"] for r in rows] == [CONV]


def test_sessionstart_without_worker_marker_adds_no_pointer(home, monkeypatch, capsys):
    monkeypatch.delenv(_worker_env(), raising=False)
    monkeypatch.setattr(sess, "register", lambda *a: True)
    monkeypatch.setattr(sess.json, "load", lambda f: {})
    sess.main()
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    assert [s["systemMessage"]["systemMessage"] for s in steps] == [sess.NOTE]


def test_sessionstart_injects_repo_claude_md_from_root_and_subdir(home, tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    sub = repo / "a" / "b"
    (repo / ".git").mkdir(parents=True)
    sub.mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("# Root Standing\nBe concise.\n", encoding="utf-8")
    (sub / "CLAUDE.md").write_text("# Subdir Standing\nLocal rule.\n", encoding="utf-8")
    monkeypatch.delenv(_worker_env(), raising=False)
    monkeypatch.setattr(sess, "register", lambda *a: True)
    monkeypatch.setattr(sess.json, "load", lambda f: {"cwd": str(sub)})
    assert sess.main() == 0
    out = json.loads(capsys.readouterr().out)
    steps = out["injectSteps"]
    assert len(steps) == 2
    assert steps[0]["systemMessage"]["systemMessage"] == sess.NOTE
    msg = steps[1]["systemMessage"]["systemMessage"]
    assert "metadata" not in steps[1]["systemMessage"]
    assert f"[Project standing conventions: {(repo / 'CLAUDE.md').resolve()}]" in msg
    assert f"[Project standing conventions: {(sub / 'CLAUDE.md').resolve()}]" in msg
    assert msg.index("Be concise.") < msg.index("Local rule.")


def test_repo_conventions_read_agents_md_when_claude_md_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(sess, "_trusted_workspaces", lambda: [])
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# Agents Standing\nUse AGENTS.\n", encoding="utf-8")
    text = sess._repo_claude_md(str(repo))
    assert text is not None
    assert f"[Project standing conventions: {(repo / 'AGENTS.md').resolve()}]" in text
    assert "Use AGENTS." in text


def test_repo_conventions_prefer_claude_md_when_both_exist(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("claude text\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("agents text\n", encoding="utf-8")
    text = sess._repo_claude_md(str(repo))
    assert text is not None and "claude text" in text and "agents text" not in text


def test_sessionstart_missing_claude_md_injects_nothing_extra(home, tmp_path, monkeypatch, capsys):
    repo = tmp_path / "empty_repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.delenv(_worker_env(), raising=False)
    monkeypatch.setattr(sess, "register", lambda *a: True)
    monkeypatch.setattr(sess.json, "load", lambda f: {"cwd": str(repo)})
    assert sess.main() == 0
    steps = json.loads(capsys.readouterr().out)["injectSteps"]
    assert [s["systemMessage"]["systemMessage"] for s in steps] == [sess.NOTE]


def test_sessionstart_oversize_claude_md_truncates_on_line_boundary(tmp_path):
    repo = tmp_path / "big_repo"
    (repo / ".git").mkdir(parents=True)
    lines = [f"line-{i:03d}: " + ("x" * 80) for i in range(50)]
    (repo / "CLAUDE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    capped = sess._repo_claude_md(str(repo), max_bytes=600)
    assert capped is not None
    assert len(capped.encode("utf-8")) <= 600
    assert "x" * 80 in capped and "Truncated" in capped
    assert str(repo / "CLAUDE.md") in capped


def _engine_root() -> str:
    # trap: the engine root is coordinator_core's parent, which is this checkout's root only in agent-klabauter.
    import coordinator_core
    return str(Path(coordinator_core.__file__).resolve().parents[1])


def stub_lifecycle(monkeypatch, verdict):
    from coordinator_core.host_hooks import codex_lifecycle
    seen = []
    monkeypatch.setattr(codex_lifecycle, "handle", lambda payload, env: seen.append(payload) or dict(verdict))
    return seen


def test_stop_block_verdict_is_emitted_as_agy_continue(home, monkeypatch):
    stub_lifecycle(monkeypatch, {"decision": "block", "reason": "keep going"})
    out = pre._lifecycle_reply("Stop", {"conversationId": CONV}, _engine_root())
    assert out == {"decision": "continue", "reason": "keep going"}


@pytest.mark.parametrize("key", ["continuationActive", "stop_hook_active", "stopHookActive"])
def test_stop_continuation_flag_reaches_the_engine_as_stop_hook_active(home, monkeypatch, key):
    seen = stub_lifecycle(monkeypatch, {})
    pre._lifecycle_reply("Stop", {"conversationId": CONV, key: True}, _engine_root())
    assert seen[0]["stop_hook_active"] is True


def test_stop_without_continuation_flag_leaves_stop_hook_active_unset(home, monkeypatch):
    seen = stub_lifecycle(monkeypatch, {})
    pre._lifecycle_reply("Stop", {"conversationId": CONV, "continuationActive": False}, _engine_root())
    assert "stop_hook_active" not in seen[0]


def test_stop_block_without_reason_emits_nothing_to_continue(home, monkeypatch):
    stub_lifecycle(monkeypatch, {"decision": "block"})
    assert pre._lifecycle_reply("Stop", {"conversationId": CONV}, _engine_root()) == {}


def test_sessionstart_script_hardcodes_no_home_path():
    text = (BIN / "unimatrix-agy-hook-sessionstart.py").read_text()
    assert "/Users/" not in text


def test_sessionstart_registers_external_session_when_stamped_engine_root_present(home, tmp_path, monkeypatch):
    from coordinator_core.session import external_registry
    recorded = []
    monkeypatch.setattr(external_registry, "register_current", lambda p: recorded.append(p) or p)
    fake_root = tmp_path / "eng"
    (fake_root / "coordinator_core").mkdir(parents=True)
    (fake_root / "coordinator_core" / "_engine_stamp").write_text("stamp\n", encoding="utf-8")
    rec_file = home / "unimatrix" / "agy-legs" / f"{CONV}.json"
    rec_file.parent.mkdir(parents=True)
    rec_file.write_text(json.dumps({"conversation": CONV, "cwd": str(tmp_path)}), encoding="utf-8")
    assert sess.register_external_session(CONV, str(tmp_path), rec_file, engine_root=str(fake_root)) is True
    assert len(recorded) == 1
    assert recorded[0]["provider"] == "agy"
    assert recorded[0]["session_id"] == CONV
    assert recorded[0]["cwd"] == str(tmp_path)
    assert recorded[0]["hook_event_name"] == "SessionStart"
    assert recorded[0]["source"] == "startup"
    assert recorded[0]["name"].startswith("agy-")
    # Unstamped engine root returns False silently
    unstamped = tmp_path / "unstamped"
    unstamped.mkdir()
    assert sess.register_external_session(CONV, str(tmp_path), rec_file, engine_root=str(unstamped)) is False


@pytest.mark.usefixtures("proved_root")
@pytest.mark.parametrize("cold", [False, True])
def test_sessionstart_alone_registers_the_roster_row_with_the_roster_name(home, tmp_path, monkeypatch, capsys, cold):
    from coordinator_core.session import external_registry
    recorded = []
    monkeypatch.setattr(external_registry, "register_current", lambda p: recorded.append(p) or p)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned a pending leg process"))
    monkeypatch.setattr(pre, "agy_ancestor_pid", os.getpid)
    loader = sess.load_sibling
    monkeypatch.setattr(sess, "load_sibling", lambda name: pre if name == "unimatrix-agy-hook-pretool" else loader(name))
    fake_root = tmp_path / "eng"
    (fake_root / "coordinator_core").mkdir(parents=True)
    (fake_root / "coordinator_core" / "_engine_stamp").write_text("stamp\n", encoding="utf-8")
    payload = {"conversationId": CONV, "workspacePaths": [str(tmp_path)]}
    if cold:
        store = tmp_path / "unreadable-store"
        store.mkdir()
        (store / f"{CONV}.db").write_bytes(b"not a SQLite database")
        monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
        payload.update(rootConversationId=CONV, parentConversationId=None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert sess.main(["--engine-root", str(fake_root)]) == 0
    out = json.loads(capsys.readouterr().out)
    if cold:
        # main's session_role takes no root proof from payload rootConversationId: an unreadable store never enrolls
        messages = [s["systemMessage"]["systemMessage"] for s in out.get("injectSteps", [])]
        assert sess.NOTE not in messages
        assert not record_path(home).exists() and recorded == []
        return
    messages = out["injectSteps"]
    assert {"systemMessage": {"systemMessage": sess.NOTE}} in messages
    leg = json.loads(record_path(home).read_text())
    assert (leg["mode"], leg["agy_pid"], leg["cwd"]) == ("pending", os.getpid(), str(tmp_path))
    assert leg["agy_proc_start"]
    assert [(p["session_id"], p["provider"], p["hook_event_name"]) for p in recorded] == [(CONV, "agy", "SessionStart")]
    assert recorded[0]["cwd"] == str(tmp_path)
    assert recorded[0]["name"].startswith("agy-")


@pytest.mark.parametrize("native_root", [False, True])
def test_sessionstart_refusal_does_not_enroll_an_existing_pending_leg(home, monkeypatch, native_root):
    from _unimatrix import proc

    path = record_path(home)
    path.parent.mkdir(parents=True)
    old = {"conversation": CONV, "mode": "pending", "cwd": str(home),
           "agy_pid": os.getpid(), "agy_proc_start": proc.proc_start(os.getpid())}
    path.write_text(json.dumps(old))
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(sess, "bind_peer", lambda *a: pytest.fail("published a refused peer"))
    monkeypatch.setattr(sess, "register_external_session", lambda *a, **k: pytest.fail("published a refused session"))
    payload = {"conversationId": CONV, "cwd": str(home)}
    if native_root:
        monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(home / "missing-store"))
        monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
        payload["rootConversationId"] = CONV
    assert sess.register(payload, agy_pid=None) is False
    assert json.loads(path.read_text()) == old


# --- agy ancestor walk and workspace cwd ------------------------------------------------------

def fake_tree(rows):
    """Process table reader over {pid: (ppid, name)}."""
    return rows.get


HOOK_PID, LAUNCHER_PID, AGY_PID = 100, 200, 300
AGY_TREE = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (AGY_PID, "cmd.exe"),
            AGY_PID: (400, "agy.exe"), 400: (1, "explorer.exe")}


def test_ancestor_walk_skips_the_intermediate_and_returns_agy():
    assert pre.agy_ancestor_pid(fake_tree(AGY_TREE), start=HOOK_PID) == AGY_PID


def test_ancestor_walk_takes_the_nearest_agy():
    tree = {**AGY_TREE, 400: (500, "agy.exe"), 500: (1, "agy.exe")}
    assert pre.agy_ancestor_pid(fake_tree(tree), start=HOOK_PID) == AGY_PID


def test_ancestor_walk_never_takes_a_non_agy_parent(capsys):
    tree = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (400, "cmd.exe"), 400: (1, "explorer.exe")}
    assert pre.agy_ancestor_pid(fake_tree(tree), start=HOOK_PID) is None
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("daemon", ["agy-daemon.exe", "agy_daemon", "antigravity-ls"])
def test_ancestor_walk_resolves_the_daemon_without_stderr(daemon, capsys):
    tree = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (2895, "cmd.exe"), 2895: (1, daemon)}
    assert pre.agy_ancestor_pid(fake_tree(tree), start=HOOK_PID) == 2895
    assert capsys.readouterr().err == ""


def test_ancestor_walk_prefers_the_cli_over_a_nearer_daemon():
    tree = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (2895, "cmd.exe"), 2895: (AGY_PID, "agy-daemon.exe"),
            AGY_PID: (1, "agy.exe")}
    assert pre.agy_ancestor_pid(fake_tree(tree), start=HOOK_PID) == AGY_PID


def test_ancestor_walk_refuses_look_alike_names(capsys):
    tree = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (400, "cmd.exe"), 400: (1, "agyx.exe")}
    assert pre.agy_ancestor_pid(fake_tree(tree), start=HOOK_PID) is None


def test_ancestor_walk_respects_the_depth_bound():
    tree = {i: (i + 1, "cmd.exe") for i in range(1, 20)}
    tree[20] = (21, "agy.exe")
    tree[21] = (1, "x")
    assert pre.agy_ancestor_pid(fake_tree(tree), start=1, max_depth=3) is None
    assert pre.agy_ancestor_pid(fake_tree(tree), start=1, max_depth=30) == 20


def test_ancestor_walk_survives_cycles_and_a_missing_table():
    assert pre.agy_ancestor_pid(fake_tree({1: (2, "a"), 2: (1, "b")}), start=1) is None
    assert pre.agy_ancestor_pid(fake_tree({}), start=1) is None


def test_ancestor_walk_with_no_process_table_is_none(monkeypatch):
    monkeypatch.setattr(pre, "_proc_reader", lambda: None)
    assert pre.agy_ancestor_pid() is None


def test_ancestor_walk_spawns_no_subprocess(monkeypatch):
    def boom(*a, **k):
        pytest.fail("spawned a process")
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    assert pre.agy_ancestor_pid(fake_tree(AGY_TREE), start=HOOK_PID) == AGY_PID
    pre.agy_ancestor_pid()  # the real table for this process


@pytest.mark.skipif(os.name != "nt", reason="Windows snapshot")
def test_windows_snapshot_lists_this_process_with_its_parent():
    table = pre._nt_process_table()
    assert table[os.getpid()][0] == os.getppid()
    assert table[os.getpid()][1].startswith("python")


def test_pretool_main_uses_the_ancestor_not_getppid(home, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(pre, "_proc_reader", lambda: fake_tree(AGY_TREE))
    monkeypatch.setattr(pre.os, "getpid", lambda: HOOK_PID)
    monkeypatch.setattr(pre, "decide", lambda payload, agy_pid, *a: seen.append(agy_pid) or {"decision": "ask"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload())))
    pre.main()
    assert seen == [AGY_PID]


def _sess_with_tree(monkeypatch, tree, payload):
    monkeypatch.setattr(pre, "_proc_reader", lambda: fake_tree(tree))
    monkeypatch.setattr(pre.os, "getpid", lambda: HOOK_PID)
    real = sess.load_sibling
    monkeypatch.setattr(sess, "load_sibling", lambda n: pre if n == "unimatrix-agy-hook-pretool" else real(n))
    monkeypatch.setattr(sess.json, "load", lambda f: payload)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc())


@pytest.mark.usefixtures("proved_root")
def test_sessionstart_records_the_agy_ancestor_and_workspace_cwd(home, agy_env, monkeypatch, capsys):
    _sess_with_tree(monkeypatch, AGY_TREE, {"conversationId": CONV, "workspacePaths": ["/repo/x", "/other"]})
    assert sess.main() == 0
    rec = json.loads(record_path(home).read_text())
    assert (rec["agy_pid"], rec["cwd"]) == (AGY_PID, "/repo/x")


def test_sessionstart_with_no_agy_ancestor_records_none(home, agy_env, monkeypatch, capsys):
    tree = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (1, "cmd.exe")}
    _sess_with_tree(monkeypatch, tree, {"conversationId": CONV})
    assert sess.main() == 0
    assert not record_path(home).exists()
    output = capsys.readouterr()
    notes = json.loads(output.out).get("injectSteps", [])
    assert all(step["systemMessage"]["systemMessage"] != sess.NOTE for step in notes)
    assert output.err == ""


@pytest.mark.parametrize("payload,expected", [
    ({"cwd": "/c", "workspacePaths": ["/w"]}, "/w"),
    ({"cwd": "/c"}, "/c"),
    ({"cwd": "/c", "workspacePaths": []}, "/c"),
    ({"cwd": "", "workspacePaths": ["/w"]}, "/w"),
    ({"workspacePaths": ["/w", "/v"]}, "/w"),
    ({"workspacePaths": []}, None),
    ({"workspacePaths": [""]}, None),
    ({"workspacePaths": "/w"}, None),
    ({"workspacePaths": [5]}, None),
    ({}, None),
])
def test_payload_cwd_falls_back_to_first_workspace_path(payload, expected):
    assert sess.payload_cwd(payload) == expected


@pytest.mark.usefixtures("proved_root")
def test_register_stamps_workspace_cwd_when_payload_cwd_absent(home, agy_env, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: FakeProc())
    sess.register({"conversationId": CONV, "workspacePaths": ["/repo/x"]}, 77)
    assert json.loads(record_path(home).read_text())["cwd"] == "/repo/x"


def test_agy_leg_log_path_resolves_at_call_time(home, tmp_path, monkeypatch):
    monkeypatch.delenv("AGY_LEG_LOG", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CONV)
    leg = load("unimatrix-agy-leg")
    assert leg.LOG is None
    assert leg.log_path() == str(home / "unimatrix" / "agy-legs" / f"{CONV}.log")
    monkeypatch.setenv("AGY_LEG_LOG", str(tmp_path / "late.log"))
    assert leg.log_path() == str(tmp_path / "late.log")
    leg.log("hello-late")
    assert "hello-late" in (tmp_path / "late.log").read_text()


@pytest.mark.deliberate_wall_clock(reason="bounds how long a blocked guard holds the hook before the wall answers, a wait CPU time cannot see")
def test_blocked_guard_answers_fail_open_within_the_wall_and_records_hook_wall(home, monkeypatch, capsys):
    import threading
    release = threading.Event()
    guard_returned = threading.Event()
    monkeypatch.setattr(pre, "run_guard", lambda raw, root: release.wait(30) or guard_returned.set() or dict(PASS_ASK))
    monkeypatch.setattr(pre, "HOOK_WALL_SECS", 0.3)
    exits = []
    monkeypatch.setattr(pre, "_hard_exit", exits.append)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload(name="read_file"))))
    try:
        # The guard blocks until `release`, which only this test sets after main() returns: main()
        # returning at all is the proof the join gave up at the wall, with no wall-clock assertion.
        assert pre.main() == 0
        assert not guard_returned.is_set()  # main() answered while the guard was still blocked
    finally:
        release.set()
    out = json.loads(capsys.readouterr().out)
    assert_fail_open(out)
    assert exits == [0]
    rows = [json.loads(line) for line in
            (home / "host-hooks" / "host-guard-degrades.jsonl").read_text().splitlines()]
    assert [r["cause"] for r in rows] == ["hook_wall"] and rows[0]["host"] == "agy"


def test_an_irreversible_command_is_refused_when_the_wall_expires(home, monkeypatch, capsys):
    import threading
    release = threading.Event()
    monkeypatch.setattr(pre, "run_guard", lambda raw, root: release.wait(30) or dict(PASS_ASK))
    monkeypatch.setattr(pre, "HOOK_WALL_SECS", 0.3)
    monkeypatch.setattr(pre, "_hard_exit", lambda code: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload(cmd="git reset --hard"))))
    try:
        assert pre.main() == 0
    finally:
        release.set()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "deny" and "(hook_wall)" in out["reason"]
    (row,) = (home / "host-hooks" / "host-guard-degrades.jsonl").read_text().splitlines()
    assert json.loads(row)["verdict"] == "deny"


def test_prompt_guard_does_not_trip_the_wall(home, monkeypatch, capsys):
    stub_guard(monkeypatch, {"decision": "deny", "reason": "blocked"})
    exits = []
    monkeypatch.setattr(pre, "_hard_exit", exits.append)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(run_payload(name="read_file"))))
    assert pre.main() == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "deny"
    assert exits == [] and not (home / "host-hooks").exists()


def test_siblings_are_executed_once_per_process(monkeypatch):
    monkeypatch.setattr(pre, "_SIBLINGS", {})
    assert pre.load_sibling("unimatrix-roster") is pre.load_sibling("unimatrix-roster")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libproc")
def test_darwin_proc_reader_resolves_self_without_subprocess(monkeypatch):
    def boom(*a, **k):
        pytest.fail("spawned a process")
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    reader = pre._proc_reader()
    assert reader is not None
    ppid, name = reader(os.getpid())
    assert ppid == os.getppid() and "python" in name


PASS_ASK = {"decision": "ask"}


def test_preinvocation_drains_a_spool_written_pending_record(home, capsys, monkeypatch):
    spec = importlib.util.spec_from_file_location("agy_spool_for_hook_test", BIN / "_unimatrix" / "agy_spool.py")
    spool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(spool)
    d = home / "unimatrix" / "agy-legs"
    assert spool.ensure_pending_record(d, CONV, name="agy-session-x", cwd="/w") is True
    record = json.loads((d / f"{CONV}.json").read_text())
    assert record["mode"] == "pending" and "pid" not in record and "agy_pid" not in record
    spool.spool_append(d, CONV, "[from doe-b9 on machine-a · abc]\nhello", "doe-b9")
    steps = _preinvocation(monkeypatch, capsys)["injectSteps"]
    assert len(steps) == 1 and "hello" in steps[0]["systemMessage"]["systemMessage"]
    assert not list(d.glob(f"{CONV}.queue.claimed.*"))
    assert _preinvocation(monkeypatch, capsys) == {}


def test_spool_without_any_pending_record_is_left_undrained(home, capsys, monkeypatch):
    d = home / "unimatrix" / "agy-legs"
    d.mkdir(parents=True)
    (d / f"{CONV}.queue.jsonl").write_text(json.dumps({"text": "x"}) + "\n")
    assert _preinvocation(monkeypatch, capsys) == {}
    assert (d / f"{CONV}.queue.jsonl").read_text() != ""


def test_router_request_refusal_exits_nonzero_with_reason_while_hook_stays_zero(home, agy_env, monkeypatch, capsys):
    monkeypatch.setattr(launch.subprocess, "Popen", lambda cmd, **kw: FakeProc())
    monkeypatch.setattr(launch, "_start_locked", lambda *a: "dead-leg")
    router_req = json.dumps({"conversationId": CONV, "routerStarted": True})
    assert launch.main(["--request", router_req]) == 1
    assert "dead-leg" in capsys.readouterr().err
    assert launch.main(["--request", json.dumps({"conversationId": CONV})]) == 0
    assert launch.main(["--conversation", CONV, "--agy-pid", "99"]) == 0
    assert capsys.readouterr().err == ""


def _spooled_pending(home, texts):
    spec = importlib.util.spec_from_file_location("agy_spool_for_drain_test", BIN / "_unimatrix" / "agy_spool.py")
    spool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(spool)
    d = home / "unimatrix" / "agy-legs"
    assert spool.ensure_pending_record(d, CONV, name="agy-session-x", cwd="/w") is True
    return d, [spool.spool_append(d, CONV, t, "doe-b9") for t in texts]


def _log_lines(d):
    return [ln.split(" ", 1)[1] for ln in (d / f"{CONV}.log").read_text().splitlines()]


def _spool_ids(d):
    return [json.loads(x)["id"] for x in (d / f"{CONV}.queue.jsonl").read_text().splitlines()]


def test_drain_of_two_spooled_rows_is_logged_with_each_id_and_the_reply_bytes(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one", "two"])
    out = _preinvocation(monkeypatch, capsys)
    assert len(out["injectSteps"]) == 2
    drain = [ln for ln in _log_lines(d) if ln.startswith("hook drain 2 ids=")]
    assert len(drain) == 1 and all(f"{i}:emitted" in drain[0] for i in ids)
    assert f"bytes={len(json.dumps(out).encode())}" in drain[0]
    assert _spool_ids(d) == [] and not list(d.glob(f"{CONV}.queue.claimed.*"))


def test_suppressed_emission_restores_every_row_and_logs_a_drop_per_id(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one", "two"])
    real_hint = pre.reply_hint
    monkeypatch.setattr(pre, "reply_hint", lambda sender: (_ for _ in ()).throw(RuntimeError("no reply command")))
    assert _preinvocation(monkeypatch, capsys) == {}
    assert _spool_ids(d) == ids and not list(d.glob(f"{CONV}.queue.claimed.*"))
    log = _log_lines(d)
    assert all(f"hook drop {i} reason=not-emitted" in log for i in ids)
    monkeypatch.setattr(pre, "reply_hint", real_hint)
    assert len(_preinvocation(monkeypatch, capsys)["injectSteps"]) == 2 and _spool_ids(d) == []


def test_a_reply_that_never_reached_stdout_restores_the_rows(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one"])

    def broken_pipe(*a, **k):
        raise BrokenPipeError

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": CONV})))
    monkeypatch.setattr(pre, "print", broken_pipe, raising=False)
    assert pre.main(["--event", "PreInvocation"]) == 0
    assert _spool_ids(d) == ids and not list(d.glob(f"{CONV}.queue.claimed.*"))
    assert f"hook drop {ids[0]} reason=not-emitted" in _log_lines(d)


def test_an_already_printed_row_is_logged_skip_printed_and_not_restored(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["rung already"])
    delivery = pre.load_sibling("unimatrix-agy-leg")._delivery()
    marker = delivery.delivery_marker(d / f"{CONV}.doorbell", {"id": ids[0]})
    delivery.finish_delivery(marker)
    assert _preinvocation(monkeypatch, capsys) == {}
    assert any(ln.startswith("hook drain 1 ids=") and f"{ids[0]}:skip-printed" in ln for ln in _log_lines(d))
    assert _spool_ids(d) == []
    assert _seen_ids(home) == []


def _seen_ids(home):
    path = home / "unimatrix" / "seen.jsonl"
    return [json.loads(x)["msg_id"] for x in path.read_text().splitlines()] if path.exists() else []


def test_the_preinvocation_drain_writes_one_seen_receipt_per_surfaced_id(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one", "two"])
    assert len(_preinvocation(monkeypatch, capsys)["injectSteps"]) == 2
    rows = [json.loads(x) for x in (home / "unimatrix" / "seen.jsonl").read_text().splitlines()]
    assert sorted(r["msg_id"] for r in rows) == sorted(ids)
    assert {(r["family"], r["session"]) for r in rows} == {("agy", CONV)}


def test_a_suppressed_emission_writes_no_seen_receipt(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one"])
    monkeypatch.setattr(pre, "reply_hint", lambda sender: (_ for _ in ()).throw(RuntimeError("no reply command")))
    assert _preinvocation(monkeypatch, capsys) == {}
    assert _seen_ids(home) == []


def test_the_doorbell_claim_writes_no_seen_receipt(home):
    bell = load("unimatrix-agy-doorbell")
    ddir = home / "unimatrix" / "agy-legs" / f"{CONV}.doorbell"
    ddir.mkdir(parents=True)
    (ddir / "abc123.msg").write_text(json.dumps({"id": "abc123", "text": "[doe-b9] hi"}), encoding="utf-8")
    rung = bell.claim_next(ddir)
    assert rung is not None and "hi" in bell.render(rung, CONV)
    bell.mark_printed(rung)
    assert _seen_ids(home) == []


def test_owner_guard_refusal_is_logged_and_leaves_the_spool(home, capsys, monkeypatch):
    d, ids = _spooled_pending(home, ["one"])
    record = json.loads((d / f"{CONV}.json").read_text())
    (d / f"{CONV}.json").write_text(json.dumps(dict(record, agy_pid=os.getpid())))
    liveness = pre.load_sibling("unimatrix-agy-leg")._liveness()
    monkeypatch.setattr(liveness, "agy_pending_owner_state", lambda rec: "dead")
    assert _preinvocation(monkeypatch, capsys) == {}
    assert "hook owner-refused owner-state=dead" in _log_lines(d)
    assert _spool_ids(d) == ids


def test_a_failed_enrollment_heal_logs_a_hook_line_and_the_reply_still_returns(home, monkeypatch):
    sess = load("unimatrix-agy-hook-sessionstart")

    def boom(*a, **k):
        raise RuntimeError("enroll broke")

    monkeypatch.setattr(sess, "register_external_session", boom)
    loader = pre.load_sibling
    monkeypatch.setattr(pre, "load_sibling", lambda name: sess if name == "unimatrix-agy-hook-sessionstart" else loader(name))
    import _unimatrix.session_role as sr
    monkeypatch.setattr(sr, "may_enroll", lambda host, payload: True)
    monkeypatch.setattr(sess, "payload_cwd", lambda payload: str(home))
    assert pre.pre_invocation_reply({"conversationId": CONV}) == {}
    log = (home / "unimatrix" / "agy-legs" / f"{CONV}.log").read_text(encoding="utf-8")
    assert "heal-enrollment-failed RuntimeError" in log


def test_hook_log_shares_the_leg_cap_and_resets_a_legacy_oversized_file(home):
    leg = load("unimatrix-agy-leg")
    d = home / "unimatrix" / "agy-legs"
    d.mkdir(parents=True)
    log = d / f"{CONV}.log"
    log.write_bytes(b"x" * (3 * leg.LOG_MAX_BYTES))
    pre.log_hook(CONV, "PreToolUse")
    assert log.read_text().rstrip().endswith("hook PreToolUse")
    assert log.stat().st_size < 100
    for _ in range(40):
        pre.log_hook(CONV, "PreToolUse " + "y" * 60000)
        leg.append_log(str(log), "leg " + "z" * 60000)
        assert log.stat().st_size <= leg.LOG_MAX_BYTES


def test_concurrent_hook_appends_stay_whole_lines_within_the_cap(home):
    import threading

    leg = load("unimatrix-agy-leg")
    log = home / "unimatrix" / "agy-legs" / f"{CONV}.log"
    threads = [threading.Thread(target=lambda: [pre.log_hook(CONV, "PreToolUse " + "y" * 5000) for _ in range(60)])
               for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert 0 < log.stat().st_size <= leg.LOG_MAX_BYTES
    assert all(line.endswith("y") for line in log.read_text().splitlines())


def test_hook_log_refuses_a_conversation_id_that_is_not_a_leg_name(home):
    pre.log_hook("../escape", "PreToolUse")
    assert not (home / "unimatrix" / "escape.log").exists()
    assert not (home / "unimatrix" / "agy-legs").exists()


def test_pretool_wall_preserves_the_fallback_deny(home, monkeypatch, capsys):
    import threading

    release = threading.Event()
    monkeypatch.setattr(pre, "run_guard", lambda *_: release.wait(20))
    monkeypatch.setattr(pre, "HOOK_WALL_SECS", 0.25)
    monkeypatch.setattr(pre, "_hard_exit", lambda _: None)
    raw = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git stash drop"}}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    try:
        assert pre.main(["--engine-root", str(Path(pre.__file__).resolve().parents[2])]) == 0
        assert json.loads(capsys.readouterr().out)["decision"] == "deny"
    finally:
        release.set()
