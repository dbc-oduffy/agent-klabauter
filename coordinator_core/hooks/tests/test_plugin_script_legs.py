"""The seven plugin script legs: applicability, pass-through of the script's answer, misses, the direct
start of a guard its host does not answer, real denials through a host, and one forward when the leg
and the plugin's own route script run at once."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from coordinator_core import request_cwd
from coordinator_core.ask_spool.record import pid_create_time
from coordinator_core.hooks import _preuse_phases
from coordinator_core.hooks import event_dispatch
from coordinator_core.hooks import plugin_script_legs as legs
from coordinator_core.telemetry import op_row_fields
from coordinator_core.testing.content_root import resolve_content_root
from coordinator_core.warm import foreign_hook_host as host
from coordinator_core.win_portability import no_console_creationflags

_CONTENT_ROOT = resolve_content_root()


def _plugin_root_holding(script_name: str) -> str:
    """The plugin root under the content root (nested or flat install) holding `script_name`, else ""."""
    if not _CONTENT_ROOT:
        return ""
    for root in (os.path.join(_CONTENT_ROOT, "coordinator"), _CONTENT_ROOT):
        if os.path.isfile(os.path.join(root, "hooks", "scripts", script_name)):
            return root
    return ""


def _bash(command: str) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}


def _file(event: str, tool: str, path: str) -> dict:
    return {"hook_event_name": event, "tool_name": tool, "tool_input": {"file_path": path}}


_SEND = {"hook_event_name": "PostToolUse", "tool_name": "SendMessage", "tool_input": {"to": "x"}}

CASES = {
    "hooks.plugin_leg_guard_runaway_spawn": (_bash("python tools\\x.py"), _bash("ls")),
    "hooks.plugin_leg_guard_family_stage_prompt_preamble": (_bash("codex exec go"), _bash("ls")),
    "hooks.plugin_leg_preuse_write_dispatch": (
        _file("PreToolUse", "Write", "a.txt"), _file("PreToolUse", "Read", "a.txt")),
    "hooks.plugin_leg_pretooluse_config_abs_path_guard": (
        _file("PreToolUse", "Edit", "a\\b.TOML"), _file("PreToolUse", "Edit", "a.txt")),
    "hooks.plugin_leg_guard_python_syntax_on_write": (
        _file("PreToolUse", "Write", "coordinator/hooks/a.py"), _file("PreToolUse", "Write", "tools/a.py")),
    "hooks.plugin_leg_postuse_sendmessage_unimatrix_route": (_SEND, _bash("ls")),
    "hooks.plugin_leg_postuse_split_readme_autosync": (
        _file("PostToolUse", "Write", "d/a.md"), _file("PostToolUse", "Write", "d/a.py")),
}


GUARD_OPS = [op for op, (_, lane, _) in legs.SCRIPT_LEGS.items() if lane == "guard"]
EFFECT_OPS = [op for op in legs.SCRIPT_LEGS if op not in GUARD_OPS]


def _with_fields(fn):
    token = op_row_fields.begin()
    try:
        out = fn()
    except BaseException:
        op_row_fields.drain(token)
        raise
    return out, op_row_fields.drain(token)


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """A plugin root holding all seven scripts, and a `submit` that answers `answer`."""
    scripts = tmp_path / "plugin" / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    for leg, _, _ in legs.SCRIPT_LEGS.values():
        (scripts / f"{leg}.py").write_text("", encoding="utf-8")
    state: dict[str, Any] = {"answer": host.Answer("done", 0), "calls": []}

    def submit(*args, **kwargs):
        state["calls"].append((args, kwargs))
        return state["answer"]

    monkeypatch.setattr(host, "submit", submit)
    state["root"], state["scripts"] = str(tmp_path / "plugin"), scripts
    return state


def test_every_op_has_a_case():
    assert set(CASES) == set(legs.SCRIPT_LEGS)


@pytest.mark.parametrize("op", CASES)
def test_a_rejected_payload_never_reaches_a_host(hosted, op):
    event = {**CASES[op][1], "plugin_root": hosted["root"]}
    assert legs.run_script_leg(op, event) == {}
    assert hosted["calls"] == []


@pytest.mark.parametrize("op", CASES)
def test_an_admitted_payload_returns_the_scripts_object_unchanged(hosted, op):
    said = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}
    hosted["answer"] = host.Answer("done", 0, json.dumps(said).encode() + b"\n", started_host=True)
    event = {**CASES[op][0], "plugin_root": hosted["root"], "env": {"MARK": "1"}}

    out, fields = _with_fields(lambda: legs.run_script_leg(op, event))

    leg, lane, timeout = legs.SCRIPT_LEGS[op]
    assert out == said
    assert fields == {"started_host": True, f"script_leg_{leg.replace('-', '_')}": "done"}
    args, kwargs = hosted["calls"][0]
    assert args[2] == os.path.join(hosted["root"], "hooks", "scripts", f"{leg}.py")
    assert "env" not in json.loads(args[4])
    assert args[5]["MARK"] == "1" and args[5]["CLAUDE_PLUGIN_ROOT"] == hosted["root"]
    assert args[7] == timeout
    abandon = timeout if lane == "effect" and "route" in leg else None
    assert kwargs == {"lane": lane, "no_direct": True, "abandon": abandon}


@pytest.mark.parametrize("sent, folder", [({}, ""), ({"cwd": ""}, ""), ({"cwd": "sub"}, "sub")])
@pytest.mark.parametrize("op", CASES)
def test_a_script_runs_in_the_folder_bound_to_the_call(hosted, tmp_path, monkeypatch, op, sent, folder):
    server = tmp_path / "server"
    server.mkdir()
    monkeypatch.chdir(server)
    event = {k: v for k, v in CASES[op][0].items() if k != "cwd"}
    with request_cwd.bind(str(tmp_path / "caller")):
        legs.run_script_leg(op, {**event, **sent, "plugin_root": hosted["root"]})
    assert Path(hosted["calls"][0][0][6]) == tmp_path / "caller" / folder


@pytest.mark.parametrize("op", CASES)
def test_an_empty_stdout_is_a_silent_allow_not_a_miss(hosted, op):
    event = {**CASES[op][0], "plugin_root": hosted["root"]}
    out, fields = _with_fields(lambda: legs.run_script_leg(op, event))
    assert out == {} and "script_leg_miss" not in fields


@pytest.mark.parametrize(
    "op, how",
    [(op, how) for op in CASES for how in ("not_json", "no_script")]
    + [(op, how) for op in EFFECT_OPS for how in ("not_started", "lost")],
)
def test_no_answer_is_an_allow_that_says_so(hosted, capsys, op, how):
    leg = legs.SCRIPT_LEGS[op][0]
    if how == "no_script":
        (hosted["scripts"] / f"{leg}.py").unlink()
    elif how == "not_json":
        hosted["answer"] = host.Answer("done", 0, b"oops")
    else:
        hosted["answer"] = host.Answer(how)
    event = {**CASES[op][0], "plugin_root": hosted["root"]}

    out, fields = _with_fields(lambda: legs.run_script_leg(op, event))

    assert out == {}
    assert fields["script_leg_miss"].startswith(f"{leg}:")
    assert leg in capsys.readouterr().err
    assert bool(hosted["calls"]) is (how != "no_script")


_DENY_SCRIPT = """\
import json, os, sys
event = json.loads(sys.stdin.read())
reason = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) + "|" + os.environ["MARK"]
print(json.dumps({"hookSpecificOutput": {"hookEventName": event["hook_event_name"],
    "permissionDecision": "deny", "permissionDecisionReason": reason}}))
"""


def _reason(out: dict) -> str:
    said = out.get("hookSpecificOutput") or {}
    return said["permissionDecisionReason"] if said.get("permissionDecision") == "deny" else ""


def test_the_four_pretooluse_legs_are_the_guards():
    assert {legs.SCRIPT_LEGS[op][0] for op in GUARD_OPS} == {
        "guard-runaway-spawn", "guard-family-stage-prompt-preamble",
        "preuse-write-dispatch", "pretooluse-config-abs-path-guard"}


@pytest.mark.spawns_process
@pytest.mark.parametrize("op", GUARD_OPS)
@pytest.mark.parametrize("how", ["not_started", "running", "lost", "raises"])
def test_a_guard_its_host_does_not_answer_is_started_directly(hosted, monkeypatch, op, how):
    leg = legs.SCRIPT_LEGS[op][0]
    (hosted["scripts"] / f"{leg}.py").write_text(_DENY_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(legs, "_GUARD_HOST_SECS", 0.05)
    hosted["answer"] = host.Answer(how)
    monkeypatch.setattr(host, "result", lambda *a, **k: host.Answer("running"))
    if how == "raises":
        def refuse(*args, **kwargs):
            raise RuntimeError("no engine")
        monkeypatch.setattr(host, "submit", refuse)
    event = {**CASES[op][0], "plugin_root": hosted["root"], "env": {"MARK": "1"}}

    out, fields = _with_fields(lambda: legs.run_script_leg(op, event))

    assert _reason(out) == f"{hosted['root']}|1"
    assert fields[f"script_leg_{leg.replace('-', '_')}"] == "direct:" + ("RuntimeError" if how == "raises" else how)
    assert "script_leg_miss" not in fields


@pytest.mark.spawns_process
def test_a_direct_start_that_overruns_is_an_allow_that_says_so(hosted, monkeypatch):
    op = "hooks.plugin_leg_guard_runaway_spawn"
    (hosted["scripts"] / "guard-runaway-spawn.py").write_text("import time; time.sleep(30)", encoding="utf-8")
    hosted["answer"] = host.Answer("not_started")
    monkeypatch.setattr(_preuse_phases, "_wait_budget_s", lambda: legs._DIRECT_REPLY_SECS + 0.2)
    event = {**CASES[op][0], "plugin_root": hosted["root"]}
    out, fields = _with_fields(lambda: legs.run_script_leg(op, event))
    assert out == {} and fields["script_leg_miss"] == "guard-runaway-spawn:direct_timeout"


@pytest.mark.parametrize("op", CASES)
def test_the_sessions_plugin_root_wins_over_the_engines(hosted, tmp_path, op):
    leg = legs.SCRIPT_LEGS[op][0]
    own = tmp_path / "other"
    (own / "hooks" / "scripts").mkdir(parents=True)
    (own / "hooks" / "scripts" / f"{leg}.py").write_text("", encoding="utf-8")
    event = {**CASES[op][0], "plugin_root": hosted["root"], "env": {"CLAUDE_PLUGIN_ROOT": str(own)}}

    legs.run_script_leg(op, event)

    args, _ = hosted["calls"][0]
    assert args[0] == str(own)
    assert args[2] == os.path.join(str(own), "hooks", "scripts", f"{leg}.py")
    assert args[5]["CLAUDE_PLUGIN_ROOT"] == str(own)


def test_a_root_sent_with_the_request_wins_over_the_engines(hosted, tmp_path):
    from coordinator_core.session.caller_env import bind_caller_env

    with bind_caller_env({"CLAUDE_PLUGIN_ROOT": str(tmp_path / "other"), "MARK": "2"}):
        assert legs._plugin_root({"plugin_root": hosted["root"]}) == str(tmp_path / "other")
        assert legs.caller_env({})["MARK"] == "2"
        assert legs.caller_env({"env": {"MARK": "3"}})["MARK"] == "3"
    assert legs._plugin_root({"plugin_root": hosted["root"]}) == hosted["root"]


@pytest.mark.parametrize("op", GUARD_OPS)
def test_only_the_two_no_rewrite_legs_drop_a_rewrite(hosted, op):
    said = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"command": "y"}}}
    hosted["answer"] = host.Answer("done", 0, json.dumps(said).encode())
    event = {**CASES[op][0], "plugin_root": hosted["root"]}
    drops = legs.SCRIPT_LEGS[op][0] in ("guard-runaway-spawn", "guard-family-stage-prompt-preamble")
    assert legs.run_script_leg(op, event) == ({} if drops else said)
    said["hookSpecificOutput"]["additionalContext"] = "note"
    hosted["answer"] = host.Answer("done", 0, json.dumps(said).encode())
    out = legs.run_script_leg(op, event)["hookSpecificOutput"]
    assert out["additionalContext"] == "note" and ("updatedInput" in out) is not drops


@pytest.mark.parametrize("stdout", [b"", b'{"continue": true}', b"oops"])
def test_the_scripts_stderr_is_relayed_unchanged(hosted, capsys, stdout):
    op = "hooks.plugin_leg_postuse_split_readme_autosync"
    hosted["answer"] = host.Answer("done", 0, stdout, b"autosync refused: stale\n")
    event = {**CASES[op][0], "plugin_root": hosted["root"]}

    _with_fields(lambda: legs.run_script_leg(op, event))

    assert capsys.readouterr().err.startswith("autosync refused: stale\n")


_STUB_SEND = """\
import os, sys, time
with open(os.environ["STUB_LOG"], "a") as log:
    log.write("start\\n")
time.sleep(9)
with open(os.environ["STUB_LOG"], "a") as log:
    log.write("done\\n")
print("sent to peer")
"""


@pytest.fixture
def engine(monkeypatch):
    """A stand-in engine server process; its hosts end with it."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        **no_console_creationflags(),
    )
    identity = (proc.pid, pid_create_time(proc.pid))
    monkeypatch.setattr(host, "_in_warm_engine", lambda: True)
    monkeypatch.setattr(host, "_server_identity", lambda: identity)
    yield proc
    proc.kill()
    proc.wait(timeout=10)


def _lines(path: Path) -> list[str]:
    return path.read_text().split() if path.exists() else []


def _wait_lines(path: Path, wanted: list[str], seconds: float = 30.0) -> None:
    end = time.monotonic() + seconds
    while _lines(path) != wanted:
        assert time.monotonic() < end, _lines(path)
        time.sleep(0.05)


@pytest.fixture
def real_guards(engine, tmp_path, monkeypatch):
    """A copy of the plugin's hook scripts whose roster gives all four guards a protected act, with
    `dispatch_event` cut down to its plugin legs."""
    source = _plugin_root_holding("guard-runaway-spawn.py")
    if not source:
        pytest.skip("the coordinator plugin's hook scripts are not on this box")
    root = tmp_path / "plugin"
    scripts = root / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    for path in Path(source, "hooks", "scripts").glob("*.py"):
        shutil.copy2(path, scripts / path.name)
    prompt = Path(source, "scripts", "family_stage_prompt.py")
    if prompt.is_file():
        (root / "scripts").mkdir()
        shutil.copy2(prompt, root / "scripts" / prompt.name)
    acts = {legs.SCRIPT_LEGS[op][0]: "box-degrading" for op in GUARD_OPS}
    acts["guard-decision-record-authority"] = "box-degrading"
    roster = root / "tests" / "baselines" / "hook-registration-roster.json"
    roster.parent.mkdir(parents=True)
    roster.write_text(json.dumps({"protected_acts": acts}), encoding="utf-8")
    table = event_dispatch.ops_for
    monkeypatch.setattr(event_dispatch, "ops_for", lambda *a: tuple(
        op for op in table(*a) if op.startswith("hooks.plugin_leg_")))
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    return root, work


def _guard_case(op: str, work: Path) -> dict:
    def write(rel: str, content: str) -> dict:
        return {"hook_event_name": "PreToolUse", "tool_name": "Write",
                "tool_input": {"file_path": str(work / rel), "content": content}}

    return {
        "hooks.plugin_leg_guard_runaway_spawn": _bash("nohup python x.py &"),
        "hooks.plugin_leg_guard_family_stage_prompt_preamble": _bash("agy -p hi"),
        "hooks.plugin_leg_preuse_write_dispatch": write("docs/decisions/x.md", "a\n"),
        "hooks.plugin_leg_pretooluse_config_abs_path_guard": write("a.local.toml", "p = '\\\\srv\\share'\n"),
    }[op]


@pytest.mark.spawns_process
@pytest.mark.parametrize("op", GUARD_OPS)
def test_a_real_guard_denies_through_a_host(real_guards, op):
    root, work = real_guards
    event = {**_guard_case(op, work), "cwd": str(work), "env": {"CLAUDE_PLUGIN_ROOT": str(root)}}
    field = f"script_leg_{legs.SCRIPT_LEGS[op][0].replace('-', '_')}"
    end = time.monotonic() + 60
    while True:
        out, fields = _with_fields(lambda: event_dispatch.dispatch_event(event))
        assert _reason(out), (out, fields)  # denied from the first call on, host up or not
        if fields.get(field) == "done":
            return
        assert time.monotonic() < end, fields


@pytest.mark.spawns_process
def test_the_real_syntax_script_advises_through_a_host_and_never_refuses(real_guards, tmp_path, monkeypatch):
    root, work = real_guards
    # external-constraint: the script imports a helper from a stamped engine root and is silent without one.
    package = tmp_path / "engine" / "coordinator_core"
    package.mkdir(parents=True)
    (package / "_engine_stamp").write_text("sha:0\n", encoding="utf-8")
    real = Path(legs.__file__).resolve().parents[1]
    (package / "__init__.py").write_text(f"__path__.append({str(real)!r})\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(package.parent))
    op = "hooks.plugin_leg_guard_python_syntax_on_write"

    def write(content: str) -> dict:
        return {"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(work),
                "tool_input": {"file_path": str(work / "coordinator" / "x.py"), "content": content},
                "env": {"CLAUDE_PLUGIN_ROOT": str(root)}}

    end = time.monotonic() + 60
    while True:
        out, fields = _with_fields(lambda: legs._python_syntax(write("def f(:\n")))
        if fields.get("script_leg_guard_python_syntax_on_write") == "done":
            break
        assert out == {} and time.monotonic() < end, (out, fields)
    said = out.get("hookSpecificOutput")
    assert said, (out, fields)
    assert said["permissionDecision"] == "allow"
    assert "unparseable at line 1" in said["additionalContext"]
    assert "cannot land" not in said["additionalContext"]
    assert legs._python_syntax(write("def f():\n    return 1\n")) == {}


@pytest.mark.spawns_process
@pytest.mark.parametrize("op", GUARD_OPS)
def test_a_real_guard_denies_while_its_host_is_held(real_guards, op):
    root, work = real_guards
    slow, mark = root / "hooks" / "scripts" / "slow.py", work / "running"
    slow.write_text(f"import time; open({str(mark)!r}, 'w').close(); time.sleep(20)", encoding="utf-8")
    event = {**_guard_case(op, work), "cwd": str(work), "env": {"CLAUDE_PLUGIN_ROOT": str(root)}}
    env = {**legs.caller_env(event), "CLAUDE_PLUGIN_ROOT": str(root)}
    end = time.monotonic() + 60
    while not mark.exists():
        assert time.monotonic() < end, "the host never ran the slow script"
        host.submit(str(root), None, str(slow), (), b"{}", env, str(work), 60.0, os.urandom(16).hex(),
                    lane="guard", no_direct=True, abandon=60.0)

    out, fields = _with_fields(lambda: event_dispatch.dispatch_event(event))

    assert _reason(out), (out, fields)
    field = f"script_leg_{legs.SCRIPT_LEGS[op][0].replace('-', '_')}"
    assert fields[field] == "direct:not_started"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_forward_that_outlasts_the_hook_deadline_is_sent_once_and_completes(engine, tmp_path, monkeypatch):
    op = "hooks.plugin_leg_postuse_sendmessage_unimatrix_route"
    name = legs.SCRIPT_LEGS[op][0]
    root = _plugin_root_holding(f"{name}.py")
    if not root:
        pytest.skip("the coordinator plugin's route script is not on this box")
    script = legs._script_path(root, name)
    settings, config, log = tmp_path / "settings", tmp_path / "claude", tmp_path / "sends.log"
    (settings / "unimatrix").mkdir(parents=True)
    (settings / "unimatrix" / "unimatrix-send.py").write_text(_STUB_SEND, encoding="utf-8")
    (config / "sessions").mkdir(parents=True)
    peer = {"name": "peer.otherbox", "pid": os.getpid(), "sessionId": "s-1", "vendor": "claude"}
    (config / "sessions" / "1.json").write_text(json.dumps(peer), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    env = {
        "COORDINATOR_SETTINGS_HOME": str(settings),
        "CLAUDE_CONFIG_DIR": str(config),
        "STUB_LOG": str(log),
    }
    event = {
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "SendMessage",
        "tool_input": {"to": "peer.otherbox", "message": "hi"},
        "tool_use_id": "toolu_once",
        "error": "No agent named 'peer.otherbox' is reachable",
        "cwd": str(tmp_path),
        "env": env,
        "plugin_root": root,
    }
    warm_up = {**event, "agent_id": "sub"}
    end = time.monotonic() + 30
    while _with_fields(lambda: legs.run_script_leg(op, warm_up))[1].get("script_leg_miss"):
        assert time.monotonic() < end, "no effect-lane host"

    answered: dict = {}

    def leg_side() -> None:
        _preuse_phases.bind_pool_budget(time.monotonic() + 3.0)
        try:
            answered["out"] = _preuse_phases.run_phased(op, event, lambda e: legs.run_script_leg(op, e))
        finally:
            _preuse_phases.bind_pool_budget(None)

    thread = threading.Thread(target=leg_side)
    thread.start()
    _wait_lines(log, ["start"])
    direct = subprocess.run(
        [sys.executable, script],
        input=json.dumps({k: v for k, v in event.items() if k != "env"}).encode(),
        env={**legs.caller_env(event), "CLAUDE_PLUGIN_ROOT": root},
        cwd=str(tmp_path),
        capture_output=True,
        timeout=60,
        **no_console_creationflags(),
    )
    thread.join(30)

    assert b"already forwarded by hook" in direct.stdout
    said = answered["out"]["hookSpecificOutput"]
    assert said["hookEventName"] == "PostToolUseFailure"
    assert "in progress" in said["additionalContext"]
    _wait_lines(log, ["start", "done"])
