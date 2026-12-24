from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ROOT = Path(__file__).resolve().parents[3]


def run(host, stdin, tmp_path):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-m", "coordinator_core.tui_status", host], input=stdin, text=True,
                          encoding="utf-8", capture_output=True, cwd=ROOT, env=env, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_grok_stdin_prints_name_context_and_spend(tmp_path):
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text(json.dumps({"peers": [{"vendor": "grok", "target": "s1", "name": "grok-one"}]}), encoding="utf-8")
    (tmp_path / "unimatrix" / "router").mkdir()
    (tmp_path / "unimatrix" / "router" / "footer-routes.json").write_text(
        json.dumps({"grok": {"s1": "grok-one"}}), encoding="utf-8")
    payload = {"session_id": "s1", "context_window": {"remaining_percentage": 60},
               "auto_compact_threshold_percent": 80, "cost": {"total_cost_usd": 2}}
    done = run("grok", json.dumps(payload), tmp_path)
    assert done.returncode == 0
    assert done.stdout.strip() == "grok-one · ▰▰▱▱▱ 50% ctx · ~$2.00 · wf idle"
    assert "unknown" not in done.stdout


def test_agy_stdin_without_threshold_prints_labelled_window_context(tmp_path):
    done = run("agy", json.dumps({"session_id": "x", "remaining_percentage": 70, "cost": 1}), tmp_path)
    assert done.returncode == 0
    assert done.stdout.strip() == "▰▰▱▱▱ 30% win · ~$1.00 · wf idle"


def test_no_argument_prints_one_line_per_family_and_a_conformant_count(tmp_path):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    done = subprocess.run([sys.executable, "-m", "coordinator_core.tui_status"], text=True, encoding="utf-8",
                          capture_output=True, cwd=ROOT, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines[:6]] == ["claude", "codex", "grok", "agy", "vibe", "muse"]
    assert lines[6].startswith("conformant ") and lines[6].endswith("/6")


ANSI = re.compile(r"\x1b\[[0-9;]*m")
GAUGE = re.compile(r"[▰▱]{5} \d+% ctx")
DOOR = ROOT / "coordinator" / "bin" / "statusline.py"
FAMILIES = ["claude", "codex", "grok", "agy", "vibe", "muse"]


def door(host, payload, tmp_path):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "COORDINATOR_ENGINE_ROOT": str(ROOT),
           "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
    argv = [sys.executable, str(DOOR), *([host] if host else [])]
    return subprocess.run(argv, input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True,
                          cwd=ROOT, env=env, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def door_line(done):
    """The status line: stdout minus the engine-split diagnostic (stderr-class noise some boxes print)."""
    return [ln for ln in done.stdout.splitlines() if ln and not ln.startswith("engine split:")]


def register_peer(tmp_path, vendor, session, name):
    peers = tmp_path / "unimatrix" / "peers.json"
    peers.parent.mkdir(exist_ok=True)
    peers.write_text(json.dumps({"peers": [{"vendor": vendor, "target": session, "name": name}]}), encoding="utf-8")
    (tmp_path / "unimatrix" / "router").mkdir(exist_ok=True)
    (tmp_path / "unimatrix" / "router" / "footer-routes.json").write_text(
        json.dumps({vendor: {session: name}}), encoding="utf-8")


def test_conformance_entrypoint_is_six_of_six_with_identical_canonical_lines(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
    env.update(COORDINATOR_SETTINGS_HOME=str(tmp_path), PYTHONIOENCODING="utf-8", COLUMNS="200")
    done = subprocess.run([sys.executable, "-m", "coordinator_core.tui_status"], text=True, encoding="utf-8",
                          capture_output=True, cwd=ROOT, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert lines[-1] == "conformant 6/6", done.stdout
    rows = dict(line.split(": ", 1) for line in lines[:6])
    assert list(rows) == FAMILIES
    assert len(set(rows.values())) == 1, rows
    parts = ANSI.sub("", rows["claude"]).split(" · ")
    gauge = next(i for i, part in enumerate(parts) if GAUGE.fullmatch(part))
    assert gauge == 3
    assert parts[1:3] == ["opus", "high"]
    assert parts[4].startswith("~$") and parts[5].startswith("wf ") and parts[-1] == "repo"


def test_door_agy_strips_duplicate_effort_and_populates_gauge_spend_and_wf(tmp_path):
    register_peer(tmp_path, "agy", "s1", "agy-one")
    payload = {"session_id": "s1", "cost": 1.5,
               "model": {"id": "Gemini 4 Carbon (Medium)", "display_name": "Gemini 4 Carbon (Medium)",
                         "effort": "medium"},
               "current_usage": {"input_tokens": 50000, "cache_creation_input_tokens": 0,
                                 "cache_read_input_tokens": 10000}}
    done = door("agy", payload, tmp_path)
    assert done.returncode == 0
    (line,) = door_line(done)
    assert "(Medium)" not in line
    parts = line.split(" · ")
    assert parts[:3] == ["agy-one", "Gemini 4 Carbon", "medium"]
    assert GAUGE.fullmatch(parts[3]) and "—" not in parts[3] and "unknown" not in line
    assert parts[4] == "~$1.50" and parts[5].startswith("wf ")


def test_door_grok_renders_effort_and_context(tmp_path):
    register_peer(tmp_path, "grok", "s1", "grok-one")
    payload = {"session_id": "s1", "model": {"id": "grok-4"}, "effort": {"level": "medium"},
               "context_window": {"context_tokens": 40000, "context_window_size": 200000},
               "auto_compact_threshold_percent": 80, "cost": {"total_cost_usd": 2}}
    done = door("grok", payload, tmp_path)
    assert done.returncode == 0
    (line,) = door_line(done)
    parts = line.split(" · ")
    assert parts[:3] == ["grok-one", "grok-4", "medium"]
    assert GAUGE.fullmatch(parts[3]) and parts[4] == "~$2.00" and parts[5].startswith("wf ")


def test_door_default_claude_host_renders_canonical_order(tmp_path):
    payload = {"session_id": "s1", "model": {"id": "claude-opus-4-5", "display_name": "Opus"},
               "context_window": {"used_percentage": 30, "context_window_size": 200000},
               "effort": {"level": "high"}}
    done = door(None, payload, tmp_path)
    assert done.returncode == 0
    (line,) = door_line(done)
    parts = line.split(" · ")
    assert parts[:2] == ["Opus", "high"] and GAUGE.fullmatch(parts[2])


def test_bad_json_or_unknown_host_exits_zero_with_unknown(tmp_path):
    for host, stdin in (("grok", "{not json"), ("agy", ""), ("nope", "{}"), ("grok", "[1]")):
        done = run(host, stdin, tmp_path)
        assert done.returncode == 0 and done.stdout.strip() == "unknown · unknown · wf idle"


BIN = ROOT / "coordinator" / "bin"
PERCENT_GAUGE = re.compile(r"[▰▱]{5} \d+%")
VIBE_CONFIG = ('[[models]]\nname = "mistral-large-4"\nauto_compact_threshold = 100000\n'
               'input_price = 0.5\noutput_price = 1.5\ncached_input_price = 0.1\n')


def _sibling(filename):
    import importlib.util

    spec = importlib.util.spec_from_file_location("_c6_" + Path(filename).stem.replace("-", "_"), BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_canonical(line, name, model, effort):
    parts = ANSI.sub("", line).split(" · ")
    assert parts[:3] == [name, model, effort], line
    assert PERCENT_GAUGE.match(parts[3]), line
    assert parts[4].startswith("~$") and parts[5].startswith("wf "), line


def test_codex_hook_status_title_carries_model_and_effort_in_canonical_order():
    from coordinator_core.codex_status import hook

    value = {"alias": "codex-one", "model": "gpt-6.2-sol", "effort": "high", "context_percent": 42.0, "usd": 1.5,
             "priced_events": 1, "backlog_complete": True, "coverage": {"subagents": True, "workflows": True}}
    _assert_canonical(hook.status_title(value), "codex-one", "gpt-6.2-sol", "high")


def test_vibe_status_line_carries_model_and_effort_in_canonical_order(tmp_path, monkeypatch):
    vsc = _sibling("vibe-status-companion.py")
    sid = "947d8f79-0000-0000-0000-0000000000c6"
    session = tmp_path / "logs" / "session" / "unified" / sid
    (session / "journal").mkdir(parents=True)
    (session / "meta.json").write_text(json.dumps({"session_id": sid, "config": {"active_model": "mistral-large-4"}}))
    done = {"type": "completion_succeeded", "action_id": "a", "result": {"usage": {
        "cache_write_tokens": 0, "cached_input_tokens": 0, "input_tokens": 1000, "output_tokens": 20}}}
    (session / "journal" / "0000000000000001.jsonl").write_text(json.dumps({"payload": {"result": done}}) + "\n")
    (tmp_path / "config.toml").write_text(VIBE_CONFIG)
    monkeypatch.setenv(vsc.VIBE_EFFORT_ENV, "high")
    monkeypatch.setenv("NO_COLOR", "1")
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: type("O", (), {"alias": "vibe-one"})())
    _assert_canonical(line, "vibe-one", "mistral-large-4", "high")


def test_muse_status_row_carries_model_and_effort_in_canonical_order(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry
    from coordinator_core.tui_status.session_status import SessionStatusStore

    mc = _sibling("muse-coordinator.py")
    sid = "01a229a1-22f3-7ae3-9268-af9da81f4448"
    row = {"pid": 4242, "start_epoch": 1.0, "cwd": str(ROOT), "name": "muse-one", "address_version": 1,
           "registration_generation": "gen-1", "observed_at": 1.0}
    monkeypatch.setattr(host_session_registry, "lookup", lambda s, directory=None: row if s == sid else None)
    monkeypatch.setattr(mc, "_muse_settings", lambda: {"reasoning_effort": "high"})
    monkeypatch.setenv("NO_COLOR", "1")
    line = mc._status_row(sid, SessionStatusStore(tmp_path / "status"),
                          lambda s: ("muse-model-1", 42.0, 1.5))
    _assert_canonical(line, "muse-one", "muse-model-1", "high")


@pytest.mark.parametrize("provider,sibling,family_name", [("mistral", "vibe-status-companion.py", "vibe-two"),
                                                          ("muse", "muse-coordinator.py", "muse-two")])
def test_status_bar_line_builds_the_full_model_for_registry_rows(provider, sibling, family_name, tmp_path,
                                                                  monkeypatch):
    if str(BIN) not in sys.path:
        monkeypatch.syspath_prepend(str(BIN))
    from _unimatrix import status_bar_line as sbl

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sbl, "_lines", {})
    monkeypatch.setattr(sbl, "_matched", {})
    monkeypatch.setattr(sbl, "_session_run", lambda sid: None)
    monkeypatch.setattr(sbl, "_local_box", lambda: "testbox")
    sid = "947d8f79-0000-0000-0000-0000000000d6"
    registry_row = {"session_id": sid, "provider": provider, "pid": os.getpid(), "name": family_name,
                    "observed_at": 1.0}
    monkeypatch.setattr(sbl, "_registry", lambda: type("R", (), {
        "snapshot": lambda self: {sid: registry_row}, "lookup": lambda self, s: registry_row})())
    module = sbl._sibling(sibling)
    if provider == "muse":
        monkeypatch.setattr(module, "_muse_session_facts", lambda s: ("muse-model-1", 42.0, 1.5))
        monkeypatch.setattr(module, "_muse_settings", lambda: {"reasoning_effort": "high"})
        model, effort = "muse-model-1", "high"
    else:
        session = tmp_path / "logs" / "session" / "unified" / sid
        (session / "journal").mkdir(parents=True)
        (session / "meta.json").write_text(json.dumps({"session_id": sid,
                                                       "config": {"active_model": "mistral-large-4"}}))
        done = {"type": "completion_succeeded", "action_id": "a", "result": {"usage": {
            "cache_write_tokens": 0, "cached_input_tokens": 0, "input_tokens": 1000, "output_tokens": 20}}}
        (session / "journal" / "0000000000000001.jsonl").write_text(json.dumps({"payload": {"result": done}}) + "\n")
        (tmp_path / "config.toml").write_text(VIBE_CONFIG)
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        monkeypatch.setenv(module.VIBE_EFFORT_ENV, "high")
        model, effort = "mistral-large-4", "high"
    line = sbl.line_for_pid(provider, os.getpid())
    parts = ANSI.sub("", line).split(" · ")
    assert parts[:3] == [f"{family_name} @testbox", model, effort], line
    assert PERCENT_GAUGE.match(parts[3]) and parts[4].startswith("~$") and parts[5].startswith("wf "), line


_RUN_DOOR = ("import os, runpy, sys\n"
             "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
             "os.dup2(fd, 0)\n"
             "script = sys.argv[2]\n"
             "sys.argv = [script, *sys.argv[3:]]\n"
             "runpy.run_path(script, run_name='__main__')\n")


@pytest.mark.parametrize("host,payload", [
    ("agy", {"session_id": "s1", "cost": 1.5,
             "model": {"id": "Gemini 4 Carbon (Medium)", "display_name": "Gemini 4 Carbon (Medium)",
                       "effort": "medium"},
             "current_usage": {"input_tokens": 50000, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 10000}}),
    ("grok", {"session_id": "s1", "model": {"id": "grok-4"}, "effort": {"level": "medium"},
              "context_window": {"context_tokens": 40000, "context_window_size": 200000},
              "auto_compact_threshold_percent": 80, "cost": {"total_cost_usd": 2}}),
    ("claude", {"session_id": "s1", "model": {"id": "claude-opus-4-5", "display_name": "Opus"},
                "context_window": {"used_percentage": 30, "context_window_size": 200000},
                "effort": {"level": "high"}}),
])
def test_door_stays_under_the_process_time_and_spawn_budget(host, payload, tmp_path):
    from coordinator_core.benchmarks.process_time import batched_process_time_ms

    stdin = tmp_path / "payload.json"
    stdin.write_text(json.dumps(payload), encoding="utf-8")
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path), "COORDINATOR_ENGINE_ROOT": str(ROOT),
           "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
    result = batched_process_time_ms([sys.executable, "-c", _RUN_DOOR, str(stdin), str(DOOR), host], k=5,
                                     env=env, cwd=str(ROOT))
    assert result["rc"] == 0, result
    assert result["process_time_ms"] < 500, result
    # Windows counts the console host beside each interpreter, so the budget is "nothing beyond a bare one".
    bare = batched_process_time_ms([sys.executable, "-c", "pass"], k=5, env=env, cwd=str(ROOT))
    assert result["procs_per_call"] <= bare["procs_per_call"], (result, bare)
