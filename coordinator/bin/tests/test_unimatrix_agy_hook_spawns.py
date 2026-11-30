"""Behavior pins for the agy PreToolUse hook and the leg launcher it prefixes."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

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


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


def run_payload(*, conv=CONV, name="run_command", cmd="ls -la"):
    return {"conversationId": conv, "toolCall": {"name": name, "args": {"CommandLine": cmd}}}


def assert_fail_open(out):
    """The no-verdict answer: an allow whose reason keeps the fail-open benchmarks' marker."""
    assert out["decision"] == "allow" and "guard did not run" in out["reason"] and "overwrite" not in out


def test_no_verdict_answer_is_allow_through_the_entry_point(home):
    r = hook("{}", home)
    assert r.returncode == 0 and json.loads(r.stdout)["decision"] == "allow"


SEND = str(pre.SEND_SCRIPT)
PY = sys.executable


def test_entry_point_with_missing_engine_root_allows_without_rewrite(home):
    r = subprocess.run([sys.executable, str(PRETOOL), "--engine-root", str(home / "none")],
                       input=json.dumps(run_payload()), capture_output=True, text=True,
                       env=dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home)))
    out = json.loads(r.stdout)
    assert r.returncode == 0 and out["decision"] == "allow"
    assert "overwrite" not in out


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


def test_entry_point_passes_a_real_run_command_through_unrewritten_and_starts_no_leg(home):
    r = hook(json.dumps(run_payload()), home)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["decision"] == "allow" and "overwrite" not in out
    assert not (home / "unimatrix" / "agy-legs" / f"{CONV}.json").exists()


# --- launcher -------------------------------------------------------------------------------


class _Child:
    pid = 4242

    def poll(self):
        return None


class _LaunchRoster:
    def __init__(self, tmp_path):
        self.tmp = tmp_path

    def pid_alive(self, pid):
        return False

    def local_endpoint(self, name):
        return str(self.tmp / name)

    def console_python(self):
        return sys.executable

    def proc_start(self, pid):
        return "stamp"


def _router_start(tmp_path, monkeypatch, req):
    seen = {}
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: seen.update(env=k["env"]) or _Child())
    launch.start(req, _LaunchRoster(tmp_path), tmp_path / "legs")
    return seen, json.loads((tmp_path / "legs" / f"{CONV}.json").read_text())


def test_a_router_request_with_a_null_cwd_never_takes_the_launchers_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, rec = _router_start(tmp_path, monkeypatch, {"conversationId": CONV, "cwd": None, "routerStarted": True, "pending": True})
    assert rec["cwd"] is None


def test_a_request_without_a_cwd_key_still_takes_the_launchers_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, rec = _router_start(tmp_path, monkeypatch, {"conversationId": CONV, "agyPid": os.getpid()})
    assert rec["cwd"] == str(tmp_path)


def test_a_router_request_keeps_the_face_cwd_and_starts_a_conversation_bound_pending_leg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "t")
    seen = {}
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: seen.update(env=k["env"]) or _Child())
    launch.start({"conversationId": CONV, "cwd": "/work/repo", "routerStarted": True, "pending": True, "name": "agy-face"},
                 _LaunchRoster(tmp_path), tmp_path / "legs")
    rec = json.loads((tmp_path / "legs" / f"{CONV}.json").read_text())
    assert (rec["cwd"], rec["mode"], rec["name"], rec["agy_pid"]) == ("/work/repo", "pending", "agy-face", None)
    assert rec["procStart"] == "stamp"
    assert "owner_pid" not in rec and "AGY_LEG_OWNER_PID" not in seen["env"]
    assert seen["env"]["AGY_LEG_ROUTER_STARTED"] == "1" and "AGY_LEG_PARENT_PID" not in seen["env"]
    assert "ANTIGRAVITY_CSRF_TOKEN" not in seen["env"]


def test_a_router_request_never_replaces_a_leg_whose_process_is_alive(tmp_path, monkeypatch):
    legs = tmp_path / "legs"
    legs.mkdir()
    (legs / f"{CONV}.json").write_text(json.dumps({"pid": 7, "mode": "pending", "conversation": CONV, "name": "kept"}))
    roster = _LaunchRoster(tmp_path)
    roster.pid_alive = lambda pid: True
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: pytest.fail("a second leg was started"))
    launch.start({"conversationId": CONV, "cwd": None, "routerStarted": True, "name": "agy-face"}, roster, legs)
    assert json.loads((legs / f"{CONV}.json").read_text())["name"] == "kept"


def test_request_flag_is_read_as_given_and_a_bad_one_is_empty():
    assert launch.read_request(["--request", '{"conversationId": "c", "cwd": null}']) == {"conversationId": "c", "cwd": None}
    assert launch.read_request(["--request", "not json"]) == {}


# --- SessionStart hook ----------------------------------------------------------------------

sess = load("unimatrix-agy-hook-sessionstart")


@pytest.mark.parametrize("stdin", ["", "not json", "[1]", '{"conversationId": "../x"}'])
def test_sessionstart_entry_point_exits_zero_with_one_json_object(home, stdin):
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home))
    for k in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CONVERSATION_ID"):
        env.pop(k, None)
    p = subprocess.run([sys.executable, str(BIN / "unimatrix-agy-hook-sessionstart.py")], input=stdin,
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0 and json.loads(p.stdout) == {}


# --- agy ancestor walk and workspace cwd ------------------------------------------------------


HOOK_PID, LAUNCHER_PID, AGY_PID = 100, 200, 300
AGY_TREE = {HOOK_PID: (LAUNCHER_PID, "python.exe"), LAUNCHER_PID: (AGY_PID, "cmd.exe"),
            AGY_PID: (400, "agy.exe"), 400: (1, "explorer.exe")}


PRINT_LINES = ['agy -p="Run exactly: git grep x" --output-format json', "agy.exe --print hi", "agy --print=hi", "agy -p hi"]


DAEMON_PID, CLI_PID = 2895, 3001


PASS_ASK = {"decision": "ask"}
