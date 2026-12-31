"""line_for_pid finds a host's registry row through its process tree and never raises."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import status_bar_line as sbl  # noqa: E402

pytest.importorskip("psutil")


@pytest.fixture(autouse=True)
def _plain_text(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")


class FakeRegistry:
    def __init__(self, rows):
        self.rows = {r["session_id"]: r for r in rows}
        self.snapshots = 0
        self.lookups = 0

    def snapshot(self):
        self.snapshots += 1
        return dict(self.rows)

    def lookup(self, sid):
        self.lookups += 1
        return self.rows.get(sid)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _row(sid, pid, provider="grok", name=None, at=1.0):
    return {"session_id": sid, "provider": provider, "pid": pid, "name": name or f"{provider}-{sid}", "observed_at": at}


@pytest.fixture
def env(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(sbl, "_clock", clock)
    monkeypatch.setattr(sbl, "_lines", {})
    monkeypatch.setattr(sbl, "_matched", {})
    monkeypatch.setattr(sbl, "_session_run", lambda sid: None)
    monkeypatch.setattr(sbl, "_local_box", lambda: "testbox")
    box = {"registry": FakeRegistry([])}
    monkeypatch.setattr(sbl, "_registry", lambda: box["registry"])
    box["clock"] = clock
    return box


@pytest.fixture
def child():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    yield proc
    proc.kill()
    proc.wait()


def test_before_registration_shows_vendor_starting_never_a_name(env):
    assert sbl.line_for_pid("grok", os.getpid()) == "grok · starting"


def test_vibe_label_for_mistral_provider_before_registration(env):
    assert sbl.line_for_pid("mistral", os.getpid()) == "vibe · starting"


def test_row_whose_pid_is_a_descendant_of_the_host_pid_matches(env, child):
    env["registry"] = FakeRegistry([_row("s1", child.pid, name="grok-alpha")])
    assert sbl.line_for_pid("grok", os.getpid()) == "grok-alpha @testbox · unknown · unknown · wf idle"


def test_a_registered_vibe_pid_shows_its_route_name_and_an_estimated_cost_through_the_companion(env, child, tmp_path):
    import importlib.util
    import json
    from coordinator_core.tui_status.session_status import SessionOwner

    spec = importlib.util.spec_from_file_location("vibe_status_companion", BIN_DIR / "vibe-status-companion.py")
    companion = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(companion)
    companion._unstamped_root = lambda: None
    sid = "947d8f79-0000-0000-0000-0000000000b1"
    session = tmp_path / "logs" / "session" / "unified" / sid
    (session / "journal").mkdir(parents=True)
    (session / "meta.json").write_text(json.dumps({"config": {"active_model": "mistral-large-4-0"}}))
    done = {"type": "completion_succeeded", "action_id": "a", "result": {"usage": {
        "cache_write_tokens": 0, "cached_input_tokens": 0, "input_tokens": 1_000_000, "output_tokens": 0}}}
    (session / "journal" / "0000000000000001.jsonl").write_text(json.dumps({"payload": {"result": done}}) + "\n")
    env["registry"] = FakeRegistry([_row(sid, child.pid, provider="mistral", name="proj-mistral-box-7")])

    def render(s):
        return companion.status_line(s, tmp_path, resolve_owner=lambda x: SessionOwner(x, "g", "proj-mistral-box-7", None, None))

    line = sbl.line_for_pid("mistral", os.getpid(), render=render)
    assert line.split(" · ")[0] == "proj-mistral-box-7 @testbox"
    assert "~$0.50" in line.split(" · ")


def test_row_outside_the_tree_and_other_vendor_rows_are_ignored(env, child):
    env["registry"] = FakeRegistry([_row("s1", child.pid, provider="agy"), _row("s2", 1, name="grok-elsewhere")])
    assert sbl.line_for_pid("grok", os.getpid()) == "grok · starting"


def test_newest_registration_wins(env):
    me = os.getpid()
    env["registry"] = FakeRegistry([_row("old", me, name="grok-old", at=1), _row("new", me, name="grok-new", at=9)])
    assert sbl.line_for_pid("grok", me) == "grok-new @testbox · unknown · unknown · wf idle"


def test_render_supplies_the_host_text_and_failure_falls_back_to_the_name(env):
    me = os.getpid()
    env["registry"] = FakeRegistry([_row("s1", me, name="grok-alpha")])
    assert sbl.line_for_pid("grok", me, render=lambda sid: f"text for {sid}") == "text for s1 @testbox"

    def boom(sid):
        raise RuntimeError(sid)

    assert sbl.line_for_pid("grok", me, render=boom) == "grok-alpha @testbox · unknown · unknown · wf idle"


def test_the_fallback_renders_the_published_run_through_the_status_model(env, monkeypatch):
    me = os.getpid()
    env["registry"] = FakeRegistry([_row("s1", me, name="grok-alpha")])
    run = {"run_id": "abcd1234", "stage": "running", "terminal_outcome": None, "exit_code": None,
           "freshness": "live", "next_action": None}
    monkeypatch.setattr(sbl, "_session_run", lambda sid: run)
    assert sbl.line_for_pid("grok", me) == "grok-alpha @testbox · unknown · unknown · wf abcd1234 running"


def test_the_session_run_carries_the_whole_run_id(monkeypatch):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status import session_status

    run_id = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
    status = type("S", (), {"run": SessionRun(run_id, "running")})()
    monkeypatch.setattr(session_status.SessionStatusStore, "read", lambda self, sid: status)
    assert sbl._session_run("s1") is status.run and status.run.run_id == run_id


def test_registered_row_without_a_name_is_not_given_a_guessed_one(env):
    me = os.getpid()
    row = _row("s1", me)
    del row["name"]
    env["registry"] = FakeRegistry([row])
    assert sbl.line_for_pid("grok", me) == "grok @testbox · unnamed"


def test_a_retitled_claude_row_leads_with_its_minted_name(env, monkeypatch, tmp_path):
    me = os.getpid()
    sid = "2cb8eeb0-3e9a-4d78-8d90-f112dd9da672"
    title = "Recovery project agent-klabauter handoff pickup"
    from _unimatrix import protocol
    monkeypatch.setattr(protocol, "router_state_dir", lambda: tmp_path / "unimatrix" / "router")
    row = {**_row(sid, me, provider="claude", name=title), "nameSource": "auto", "cwd": "/work/agent-klabauter"}
    env["registry"] = FakeRegistry([row])
    assert sbl.line_for_pid("claude", me).startswith("agent-klabauter-2cb8")
    (tmp_path / "unimatrix" / "router").mkdir(parents=True)
    (tmp_path / "unimatrix" / "router" / "minted-names.json").write_text('{"%s": "agent-klabauter-1d"}' % sid)
    sbl._lines.clear()
    line = sbl.line_for_pid("claude", me)
    assert line.startswith("agent-klabauter-1d") and title not in line
    env["registry"] = FakeRegistry([{**row, "name": "agent-klabauter-1d", "nameSource": "derived"}])
    sbl._lines.clear()
    assert sbl.line_for_pid("claude", me).startswith("agent-klabauter-1d")


def test_a_non_claude_row_keeps_its_registered_name_whatever_its_nameSource(env, monkeypatch, tmp_path):
    me = os.getpid()
    from _unimatrix import protocol
    monkeypatch.setattr(protocol, "router_state_dir", lambda: tmp_path / "unimatrix" / "router")
    row = {**_row("s9", me, provider="grok", name="grok-route"), "nameSource": "engine", "cwd": "/work/agent-klabauter"}
    env["registry"] = FakeRegistry([row])
    assert sbl.line_for_pid("grok", me).startswith("grok-route")


def test_result_is_cached_for_one_second_then_refreshed(env):
    me = os.getpid()
    reg = env["registry"] = FakeRegistry([])
    assert sbl.line_for_pid("grok", me) == "grok · starting"
    reg.rows["s1"] = _row("s1", me, name="grok-alpha")
    env["clock"].now += 0.5
    assert sbl.line_for_pid("grok", me) == "grok · starting"
    env["clock"].now += 0.6
    assert sbl.line_for_pid("grok", me) == "grok-alpha @testbox · unknown · unknown · wf idle"


def test_matched_row_is_read_by_lookup_and_snapshot_returns_only_when_gone_or_after_ten_seconds(env):
    me = os.getpid()
    reg = env["registry"] = FakeRegistry([_row("s1", me, name="grok-alpha")])
    clock = env["clock"]
    sbl.line_for_pid("grok", me)
    assert (reg.snapshots, reg.lookups) == (1, 0)
    clock.now += 2
    sbl.line_for_pid("grok", me)
    clock.now += 2
    sbl.line_for_pid("grok", me)
    assert (reg.snapshots, reg.lookups) == (1, 2)
    del reg.rows["s1"]
    clock.now += 2
    assert sbl.line_for_pid("grok", me) == "grok · starting"
    assert reg.snapshots == 2
    reg.rows["s2"] = _row("s2", me, name="grok-resumed")
    clock.now += 2
    assert sbl.line_for_pid("grok", me) == "grok-resumed @testbox · unknown · unknown · wf idle"
    reg.rows["s3"] = _row("s3", me, name="grok-newer", at=99)
    clock.now += 2
    assert sbl.line_for_pid("grok", me) == "grok-resumed @testbox · unknown · unknown · wf idle"
    clock.now += 11
    assert sbl.line_for_pid("grok", me) == "grok-newer @testbox · unknown · unknown · wf idle"


def test_registry_failure_never_raises(env, monkeypatch):
    def broken():
        raise OSError("registry unreadable")

    monkeypatch.setattr(sbl, "_registry", broken)
    assert sbl.line_for_pid("codex", os.getpid()) == "codex · starting"


@pytest.mark.deliberate_wall_clock(reason="the line is asked for at every repaint; a resolver that hangs must fail here")
def test_real_registry_resolves_a_live_row_end_to_end(tmp_path, monkeypatch):
    """The production resolver, unfaked: an empty real registry gives the starting line without starting a process."""
    monkeypatch.setattr(sbl, "_lines", {})
    monkeypatch.setattr(sbl, "_matched", {})
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    started = time.monotonic()
    assert sbl.line_for_pid("grok", os.getpid()) == "grok · starting"
    assert time.monotonic() - started < 5


def test_a_renderer_that_cannot_resolve_the_route_still_shows_the_registered_name(env):
    env["registry"] = FakeRegistry([_row("s1", os.getpid(), provider="mistral", name="proj-mistral-box-7")])
    line = sbl.line_for_pid("mistral", os.getpid(), render=lambda sid: "unknown · m1 · idle · unknown · ~$0.50")
    assert line == "proj-mistral-box-7 @testbox · m1 · idle · unknown · ~$0.50"


def test_a_renderer_that_names_its_own_route_is_shown_unchanged(env):
    env["registry"] = FakeRegistry([_row("s1", os.getpid(), provider="mistral", name="proj-mistral-box-7")])
    assert sbl.line_for_pid("mistral", os.getpid(), render=lambda sid: "other-name · ~$0.50") == "other-name @testbox · ~$0.50"


def test_a_row_carrying_its_own_box_shows_that_box_not_this_one(env):
    row = _row("s1", os.getpid(), name="grok-alpha")
    row["box"] = "other-box"
    env["registry"] = FakeRegistry([row])
    assert sbl.line_for_pid("grok", os.getpid()) == "grok-alpha @other-box · unknown · unknown · wf idle"


def test_an_unresolvable_box_leaves_the_registered_line_unchanged(env, monkeypatch):
    monkeypatch.setattr(sbl, "_local_box", lambda: None)
    env["registry"] = FakeRegistry([_row("s1", os.getpid(), name="grok-alpha")])
    assert sbl.line_for_pid("grok", os.getpid()) == "grok-alpha · unknown · unknown · wf idle"


def test_real_registry_registered_row_line_carries_the_local_box(tmp_path, monkeypatch):
    """The production resolver and box lookup, unfaked: a real registry row gives a line with the local box id."""
    import json
    import psutil
    from _unimatrix.paths import local_box

    monkeypatch.setattr(sbl, "_lines", {})
    monkeypatch.setattr(sbl, "_matched", {})
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    folder = tmp_path / "host-sessions" / "grok"
    folder.mkdir(parents=True)
    sid = "947d8f79-0000-0000-0000-0000000000c1"
    row = {"schema_version": 1, "provider": "grok", "session_id": sid, "pid": os.getpid(), "name": "grok-realrow",
           "cwd": str(tmp_path), "start_epoch": psutil.Process().create_time(), "observed_at": time.time()}
    (folder / f"{sid}.json").write_text(json.dumps(row), encoding="utf-8")
    assert local_box()
    assert sbl.line_for_pid("grok", os.getpid()) == f"grok-realrow @{local_box()} · unknown · unknown · wf idle"


def test_a_fallback_line_uses_the_providers_family_glyphs_and_an_unlisted_provider_the_default(env):
    me = os.getpid()
    assert sbl._family("mistral", ("claude", "vibe")) == "vibe"
    assert sbl._family("grok", ("claude", "grok")) == "grok"
    assert sbl._family("elsewhere", ("claude", "grok")) == "claude"
    assert sbl._family(None, ("claude", "grok")) == "claude"
    env["registry"] = FakeRegistry([_row("s1", me, provider="elsewhere", name="x-alpha")])
    assert sbl.line_for_pid("elsewhere", me) == "x-alpha @testbox · unknown · unknown · wf idle"


def test_the_fallback_line_carries_the_claude_ansi_design_unless_no_color(env, monkeypatch):
    me = os.getpid()
    env["registry"] = FakeRegistry([_row("s1", me, name="grok-alpha")])
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert "\x1b[" in sbl.line_for_pid("grok", me)
    sbl._lines.clear()
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b[" not in sbl.line_for_pid("grok", me)


def test_a_synthetic_grok_row_keeps_model_and_effort_unobserved(env, tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "no-grok"))
    me = os.getpid()
    env["registry"] = FakeRegistry([_row("s1", me, name="grok-alpha")])
    assert sbl.line_for_pid("grok", me) == "grok-alpha @testbox · unknown · unknown · wf idle"


def test_a_grok_row_renders_the_model_and_effort_from_its_summary(env, tmp_path, monkeypatch):
    import json
    import urllib.parse

    sid = "01a1c2d6-f3c4-7340-92bd-257341b50f06"
    home = tmp_path / "grok"
    folder = home / "sessions" / urllib.parse.quote("/work/repo", safe="") / sid
    folder.mkdir(parents=True)
    (folder / "summary.json").write_text(json.dumps(
        {"info": {"id": sid}, "current_model_id": "grok-4.7", "reasoning_effort": "high"}), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(home))
    me = os.getpid()
    env["registry"] = FakeRegistry([_row(sid, me, name="grok-alpha")])
    assert sbl.line_for_pid("grok", me) == "grok-alpha @testbox · grok-4.7 · high · unknown · unknown · wf idle"


def test_the_default_model_reads_muse_and_vibe_facts_and_loading_them_launches_nothing(tmp_path, monkeypatch):
    import json

    def refuse(*args, **kwargs):
        raise AssertionError("loading a sibling script launched a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "execvp", refuse)
    monkeypatch.setattr(sbl, "_SIBLINGS", {})
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))
    monkeypatch.setenv("NO_COLOR", "1")
    settings = tmp_path / "xdg" / "muse" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "muse-wonder-1.0", "reasoning_effort": "high"}), encoding="utf-8")
    muse = sbl._default_status_model({"provider": "muse"}, "s-muse", "muse-ab-1")
    assert (muse.name, muse.model, muse.effort) == ("muse-ab-1", "muse-wonder-1.0", "high")
    sid = "947d8f79-0000-0000-0000-0000000000a9"
    session = tmp_path / "vibe" / "logs" / "session" / "unified" / sid
    session.mkdir(parents=True)
    (session / "meta.json").write_text(json.dumps({"config": {"active_model": "m1", "thinking": "low"}}),
                                       encoding="utf-8")
    vibe = sbl._default_status_model({"provider": "mistral"}, sid, "vibe-ab-1")
    assert (vibe.model, vibe.effort) == ("m1", "low")
    missing = sbl._default_status_model({"provider": "mistral"}, "947d8f79-0000-0000-0000-0000000000aa", "v")
    assert (missing.model, missing.effort, missing.context_pct, missing.usd) == (None, None, None, None)
