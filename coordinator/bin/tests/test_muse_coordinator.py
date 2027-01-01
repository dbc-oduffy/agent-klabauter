"""muse-coordinator resolves muse by a rung ladder, fails closed, always passes --contributor-mode off, shows the
registered name in the status row and says once when the workspace is untrusted."""

import importlib.util
import json
import sys
import os
import re
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "muse-coordinator.py"
spec = importlib.util.spec_from_file_location("muse_coordinator", BIN)
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


@pytest.fixture(autouse=True)
def _no_default_flags(monkeypatch):
    """The cases here are about the binary and the contributor flag; `test_launch_defaults.py` covers the defaults."""
    monkeypatch.setattr(mc, "_launch_flags", lambda extra: [])

NAMES = ("muse", "muse.exe", "muse.cmd")


@pytest.fixture(autouse=True)
def _not_under_a_bar_owner(monkeypatch, tmp_path):
    monkeypatch.delenv(mc.pty_bar.OWNED_ENV, raising=False)
    for worker_mark in ("COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(worker_mark, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture(autouse=True)
def admitted(monkeypatch):
    """Admit every launch without reading or reserving the real box memory."""
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(True, "ADMIT %s" % key, key, peak))
    monkeypatch.setattr(spawn_admission, "register_spawn", lambda admission, child: None)
    return spawn_admission


def test_a_held_admission_spawns_no_row_follower_and_says_so(monkeypatch, admitted, capsys):
    monkeypatch.setattr(admitted, "admit_before_spawn",
                        lambda key, peak: admitted.Admission(False, "HOLD %s: test" % key, key, peak))
    popen = []
    monkeypatch.setattr(mc.sys, "platform", "linux")
    monkeypatch.setattr(mc, "_host_pid", lambda: 777)
    monkeypatch.setattr(mc.subprocess, "Popen", lambda argv, **k: popen.append(argv))
    mc._spawn_follower(SID)
    assert popen == [] and "not admitted: HOLD muse-coordinator-row-follower" in capsys.readouterr().err


def _touch(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return str(path)


def test_muse_bin_env_var_is_the_first_rung(tmp_path):
    explicit = _touch(tmp_path / "custom" / "m.cmd")
    _touch(tmp_path / "bin" / "muse.cmd")
    env = {"MUSE_BIN": explicit, "PATH": str(tmp_path / "bin"), "PATHEXT": ".CMD"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (explicit, "MUSE_BIN")


def test_path_walk_keeps_path_order_across_bare_and_pathext_names(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    bare = _touch(first / "muse")
    _touch(second / "muse.cmd")
    env = {"PATH": f"{first}{__import__('os').pathsep}{second}", "PATHEXT": ".CMD"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (bare, "PATH")


def test_a_missing_muse_bin_falls_to_the_next_rung(tmp_path):
    on_path = _touch(tmp_path / "bin" / "muse.exe")
    env = {"MUSE_BIN": str(tmp_path / "gone"), "PATH": str(tmp_path / "bin"), "PATHEXT": ".EXE"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert got.rung == "PATH" and str(got.binary).lower() == str(on_path).lower()


def test_win32_localappdata_rung_resolves_without_path(tmp_path):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (cmd, "LOCALAPPDATA")


def test_posix_local_bin_rung_resolves_without_path(tmp_path):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    got = mc.resolve_muse_binary({"HOME": str(tmp_path), "PATH": ""}, "linux", NAMES)
    assert (got.binary, got.rung) == (muse, "~/.local/bin")


def test_the_localappdata_rung_is_not_tried_on_posix(tmp_path):
    _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "HOME": str(tmp_path / "home"), "PATH": ""}
    assert mc.resolve_muse_binary(env, "linux", NAMES).binary is None


def test_no_rung_exits_2_naming_each_rung_and_launches_nothing(tmp_path, capsys, monkeypatch):
    launched = []
    monkeypatch.setattr(mc.subprocess, "call", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(mc.os, "execv", lambda *a: launched.append(a))
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": str(tmp_path / "empty"), "MUSE_BIN": str(tmp_path / "gone")}
    assert mc.main([], env, "win32") == 2
    err = capsys.readouterr().err
    assert "MUSE_BIN" in err and "PATH walk" in err and "muse.cmd" in err
    assert launched == []


def test_posix_failure_names_the_posix_rung(tmp_path, capsys):
    assert mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux") == 2
    assert ".local/bin/muse" in capsys.readouterr().err


def test_dry_run_prints_binary_argv_and_env_delta_then_exits_0(tmp_path, capsys, monkeypatch):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    launched = []
    monkeypatch.setattr(mc.subprocess, "call", lambda *a, **k: launched.append(a))
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    for flag in ("--dry-run", "--print-config"):
        assert mc.main(["--coordinator", flag, "--cd", "/w"], env, "win32") == 0
        out = json.loads(capsys.readouterr().out)
        assert out["binary"] == cmd
        assert out["argv"] == [cmd, "--contributor-mode", "off", "--cd", "/w"]
        assert out["env_delta"] == {"COORDINATOR_AGENT_PROVIDER": "muse"}
    assert launched == []


def test_dry_run_env_delta_is_empty_when_the_provider_is_already_set(tmp_path, capsys):
    _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": "", "COORDINATOR_AGENT_PROVIDER": "other"}
    assert mc.main(["--dry-run"], env, "win32") == 0
    assert json.loads(capsys.readouterr().out)["env_delta"] == {}


@pytest.mark.parametrize("extra", [
    ["--contributor-mode", "on"],
    ["--contributor-mode=on"],
    ["--contributor-mode", "off", "--contributor-mode", "on"],
    ["--cd", "/w", "--contributor-mode", "on"],
])
def test_a_caller_contributor_mode_is_replaced_never_stacked(extra):
    argv = mc.interactive_argv("muse", extra)
    assert argv[:3] == ["muse", "--contributor-mode", "off"]
    assert sum(a.startswith("--contributor-mode") for a in argv) == 1
    assert "on" not in argv


@pytest.mark.parametrize("extra", [
    ["exec", "--json"],
    ["exec", "--contributor-mode=on", "--json"],
    ["--contributor-mode", "on", "exec", "--json"],
])
def test_exec_precedes_contributor_mode(extra):
    assert mc.interactive_argv("muse", extra) == [
        "muse", "exec", "--contributor-mode", "off", "--json",
    ]


def test_args_after_double_dash_are_the_callers_untouched():
    argv = mc.interactive_argv("muse", ["--", "--contributor-mode", "on"])
    assert argv == ["muse", "--contributor-mode", "off", "--", "--contributor-mode", "on"]


def test_win32_launch_is_a_blocking_subprocess_call_with_provider_set(tmp_path, monkeypatch):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    seen = {}
    monkeypatch.setenv("COORDINATOR_AGENT_PROVIDER", "")
    monkeypatch.delenv("COORDINATOR_AGENT_PROVIDER")
    monkeypatch.setattr(mc.subprocess, "call", lambda argv, **k: seen.update(argv=argv, kw=k) or 7)
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    assert mc.main(["--coordinator", "-p", "hi"], env, "win32") == 7
    assert seen["argv"] == [cmd, "--contributor-mode", "off", "-p", "hi"]
    assert "timeout" not in seen["kw"]
    assert mc.os.environ["COORDINATOR_AGENT_PROVIDER"] == "muse"


def test_posix_launch_execs_the_resolved_binary(tmp_path, monkeypatch):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    seen = {}
    monkeypatch.setattr(mc.os, "execv", lambda path, argv: seen.update(path=path, argv=argv))
    monkeypatch.setenv("COORDINATOR_AGENT_PROVIDER", "")
    monkeypatch.delenv("COORDINATOR_AGENT_PROVIDER")
    mc.main(["--model", "x"], {"HOME": str(tmp_path), "PATH": ""}, "linux")
    assert seen["path"] == muse
    assert seen["argv"] == [muse, "--contributor-mode", "off", "--model", "x"]


def test_the_registry_muse_binaries_are_what_the_path_walk_uses():
    assert mc._muse_binaries() == NAMES


SID = "01a229a1-22f3-7ae3-9268-af9da81f4448"
M = 1_000_000


def _rates(i=3.0, o=15.0, cr=0.3, cw=3.75):
    from coordinator_core.tui_status.session_status import EffectiveRates

    return EffectiveRates("test", i, o, cr, cw)


def _usage(model="m", i=0, o=0, cr=0, cw=0, rates="default"):
    from coordinator_core.tui_status.session_status import ModelUsage

    return ModelUsage("muse", model, i, o, cr, _rates() if rates == "default" else rates, cw)


def test_mixed_models_sum_each_models_own_rates_without_double_counting_cache():
    cheap = _usage("a", i=M, o=M, cr=M, cw=M)
    dear = _usage("b", i=2 * M, o=0, cr=0, cw=0, rates=_rates(i=10.0))
    assert mc.usage_usd((cheap, dear)) == pytest.approx(3.0 + 15.0 + 0.3 + 3.75 + 20.0)


def test_zero_usage_is_a_known_zero_even_without_rates():
    assert mc.usage_usd((_usage(rates=None),)) == 0.0


@pytest.mark.parametrize("usage", [
    None,
    (),
    (_usage(i=None),),
    (_usage(cr=None),),
    (_usage(cw=None),),
    (_usage(i=-1),),
    (_usage(i=True),),
    (_usage(i=5, rates=None),),
    (_usage(o=5, rates=_rates(o=None)),),
    (_usage(cr=5, rates=_rates(cr=None)),),
    (_usage("a", i=M), _usage("b", i=M, rates=None)),
])
def test_missing_counts_or_rates_are_unknown_not_zero(usage):
    assert mc.usage_usd(usage) is None


def _registry(monkeypatch, rows):
    from coordinator_core.session import external_registry, host_session_registry

    for module in (external_registry, host_session_registry):
        monkeypatch.setattr(module, "lookup", lambda sid, *_a, **_k: rows.get(sid))


def _row(name="repo-muse-ab-1"):
    return {"pid": 4242, "start_epoch": 1.0, "cwd": str(Path(__file__).resolve().parent), "name": name,
            "address_version": 1, "registration_generation": "gen-1", "observed_at": 1.0}


def _store(tmp_path):
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore(tmp_path / "status")


def test_the_row_shows_the_registered_address_and_reproducible_dollars(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status.session_status import registered_session_owner

    _registry(monkeypatch, {SID: _row()})
    store = _store(tmp_path)
    store.publish(registered_session_owner(SID), run=SessionRun("run-77", "running"),
                  usage=(_usage(i=M, o=M),))
    assert mc.status_row(SID, store) == "repo-muse-ab-1 · unknown · ~$18.00 · wf run-77 running"
    assert mc.status_row(SID, store) == mc.status_row(SID, store)


def test_the_row_shows_model_context_gauge_and_estimated_cost_from_native_facts(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    row = mc.status_row(SID, _store(tmp_path), facts=lambda sid: ("muse-wonder-1.0", 54.0, 117.41))
    assert row == "repo-muse-ab-1 · muse-wonder-1.0 · ▰▰▰▱▱ 54% ctx · ~$117.41 · wf idle"


def _muse_settings_file(tmp_path, doc):
    path = tmp_path / "xdg-config" / "muse" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_effort_and_a_pre_turn_one_model_come_from_muses_settings(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    _muse_settings_file(tmp_path, {"model": "muse-wonder-1.0", "reasoning_effort": "high",
                                   "model_reasoning_efforts": {"muse-wonder-1.0": "medium"}})
    nothing = lambda sid: (None, None, None)  # noqa: E731
    assert mc.status_row(SID, _store(tmp_path), facts=nothing) == (
        "repo-muse-ab-1 · muse-wonder-1.0 · medium · unknown · unknown · wf idle")
    seen = lambda sid: ("other-model", 54.0, 1.0)  # noqa: E731
    assert mc.status_row(SID, _store(tmp_path), facts=seen) == (
        "repo-muse-ab-1 · other-model · high · ▰▰▰▱▱ 54% ctx · ~$1.00 · wf idle")


def test_without_settings_the_effort_and_model_stay_unobserved(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    assert mc._muse_settings() == {}
    assert mc._muse_effort({}, None) is None and mc._muse_effort({"reasoning_effort": " "}, "m") is None
    assert mc.status_row(SID, _store(tmp_path), facts=lambda sid: (None, None, None)) == (
        "repo-muse-ab-1 · unknown · unknown · wf idle")


def test_a_terminal_outcome_replaces_the_stage_in_the_row(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status.session_status import registered_session_owner

    _registry(monkeypatch, {SID: _row()})
    store = _store(tmp_path)
    store.publish(registered_session_owner(SID), run=SessionRun("run-77", "done", terminal_outcome="landed"),
                  usage=(_usage(),))
    assert mc.status_row(SID, store) == "repo-muse-ab-1 · unknown · ~$0.00 · wf run-77 landed"


def test_without_the_muse_provider_the_address_and_dollars_show_unknown(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry

    _registry_row(tmp_path, monkeypatch, start_epoch=None)
    assert mc.status_row(SID, _store(tmp_path)) == "repo-muse-ab-1 · unknown · unknown · wf idle"
    monkeypatch.setattr(host_session_registry, "PROVIDERS", ("codex", "agy", "grok", "mistral"))
    assert mc.status_row(SID, _store(tmp_path)) == "unknown · unknown · wf idle"


def test_a_registered_session_without_a_status_record_shows_its_registered_name(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    assert mc.status_row(SID, _store(tmp_path)) == "repo-muse-ab-1 · unknown · unknown · wf idle"


def test_a_registration_without_a_versioned_address_still_shows_unknown(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: {**_row(), "address_version": 0}})
    assert mc.status_row(SID, _store(tmp_path)) == "unknown · unknown · wf idle"


def test_another_uuid_never_borrows_a_registered_address(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    assert mc.status_row("01a229a1-22f3-7ae3-9268-af9da81f4449", _store(tmp_path)) == "unknown · unknown · wf idle"


def test_status_row_flag_prints_the_row_and_never_resolves_a_binary(monkeypatch, capsys):
    monkeypatch.setattr(mc, "resolve_muse_binary", lambda *a, **k: pytest.fail("resolved a binary"))
    monkeypatch.setattr(mc, "status_row", lambda sid: f"row for {sid}")
    assert mc.main([mc.STATUS_ROW_FLAG, SID], {}, "linux") == 0
    assert capsys.readouterr().out.strip() == f"row for {SID}"


def test_status_row_flag_with_extra_arguments_is_still_a_launch(tmp_path, capsys):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    assert mc.main([mc.STATUS_ROW_FLAG, SID, "--dry-run"], {"HOME": str(tmp_path), "PATH": ""}, "linux") == 0
    assert json.loads(capsys.readouterr().out)["argv"][0] == muse


def _registry_row(tmp_path, monkeypatch, *, start_epoch, name="repo-muse-ab-1"):
    import os

    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    folder = tmp_path / "settings" / "host-sessions" / "muse"
    folder.mkdir(parents=True)
    row = {"schema_version": 1, "provider": "muse", "session_id": SID, "pid": os.getpid(),
           "start_epoch": start_epoch if start_epoch is not None else int(psutil.Process().create_time()),
           "cwd": str(tmp_path), "name": name, "address_version": 1, "registration_generation": "gen-1",
           "observed_at": 1.0}
    (folder / f"{SID}.json").write_text(json.dumps(row))


def _muse_index(tmp_path, monkeypatch, name):
    import sqlite3

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    db = tmp_path / "xdg" / "muse" / "session-index.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, session_name, logged_session_name)")
    conn.execute("INSERT INTO sessions VALUES (?, NULL, ?)", (SID, name))
    conn.commit()
    conn.close()


def test_the_row_shows_the_registered_address_and_muses_own_name_only_without_one(tmp_path, monkeypatch):
    _registry(monkeypatch, {SID: _row()})
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    _muse_index(tmp_path, monkeypatch, "swift-auriga")
    assert mc.status_row(SID, _store(tmp_path)) == "repo-muse-ab-1 · unknown · unknown · wf idle"
    (tmp_path / "xdg" / "muse" / "session-index.db").unlink()
    assert mc.status_row(SID, _store(tmp_path)) == "repo-muse-ab-1 · unknown · unknown · wf idle"


def test_the_row_falls_back_to_muses_own_name_when_nothing_is_registered(tmp_path, monkeypatch):
    _registry(monkeypatch, {})
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    _muse_index(tmp_path, monkeypatch, "swift-auriga")
    assert mc.status_row(SID, _store(tmp_path)) == "swift-auriga · unknown · unknown · wf idle"


def _launched_root(tmp_path, monkeypatch, listed=True):
    """A real child process standing in for muse, its native record and a stubbed `muse sessions --json`."""
    import subprocess as sp
    import uuid

    sys.path.insert(0, str(BIN.parent))
    from _unimatrix.adapters import muse

    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    child = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={child.pid}"}))
    rows = [{"sessionId": sid, "openedBy": "tui"}] if listed else []
    monkeypatch.setenv("MUSE_BIN", sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", lambda argv, **k: sp.CompletedProcess(argv, 0, json.dumps({"sessions": rows})))
    return muse, sid, child


def test_a_launched_root_joins_the_roster_before_any_hook_has_fired(tmp_path, monkeypatch):
    muse, sid, child = _launched_root(tmp_path, monkeypatch)
    try:
        assert muse.discover_peers() == []
        assert muse.enroll_launched(child.pid) == sid
        assert [row["target"] for row in muse.discover_peers()] == [sid]
        assert muse.enroll_launched(child.pid) == sid
    finally:
        child.kill()
        child.wait()


def test_a_launched_root_that_muse_does_not_list_never_enrolls(tmp_path, monkeypatch):
    muse, sid, child = _launched_root(tmp_path, monkeypatch, listed=False)
    try:
        assert muse.enroll_launched(child.pid) is None
        assert muse.discover_peers() == []
    finally:
        child.kill()
        child.wait()


def test_a_pid_that_is_not_this_launchers_child_never_enrolls(tmp_path, monkeypatch):
    muse, sid, child = _launched_root(tmp_path, monkeypatch)
    try:
        assert muse.enroll_launched(child.pid, parent_of=lambda pid: 1) is None
        assert muse.discover_peers() == []
    finally:
        child.kill()
        child.wait()


def test_enrollment_at_start_registers_the_session_so_the_bar_shows_its_address(tmp_path, monkeypatch):
    muse, sid, child = _launched_root(tmp_path, monkeypatch)
    registered = []
    try:
        assert mc.enroll_at_start(child.pid, register=lambda s, p: registered.append((s, p)), sleep=lambda s: None) == sid
        assert registered == [(sid, child.pid)] and [row["target"] for row in muse.discover_peers()] == [sid]
        _registry(monkeypatch, {sid: _row()})
        assert mc.status_row(sid, _store(tmp_path), facts=lambda s: (None, None, None)).startswith("repo-muse-ab-1 · ")
    finally:
        child.kill()
        child.wait()


def test_a_launched_root_is_registered_with_provider_muse_and_the_launched_process_as_host(tmp_path, monkeypatch):
    import subprocess as sp

    from coordinator_core.session import external_registry

    calls = []
    monkeypatch.setattr(external_registry, "register_current",
                        lambda payload, *a, **k: calls.append((payload, k)) or {})
    child = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        mc._register_launched(SID, child.pid)
    finally:
        child.kill()
        child.wait()
    assert len(calls) == 1
    payload, kwargs = calls[0]
    assert payload["provider"] == "muse" and payload["session_id"] == SID
    assert payload["hook_event_name"] == "SessionStart" and kwargs["host_process"].pid == child.pid


def test_enrollment_at_start_gives_up_when_the_child_is_gone_or_never_listed(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(mc, "_pid_exists", lambda pid: False)
    assert mc.enroll_at_start(4242, enroll=lambda pid: calls.append(pid), register=lambda s, p: pytest.fail("registered"),
                              sleep=lambda s: None, attempts=3) is None
    assert calls == [4242]
    calls.clear()
    monkeypatch.setattr(mc, "_pid_exists", lambda pid: True)
    assert mc.enroll_at_start(4242, enroll=lambda pid: calls.append(pid), register=lambda s, p: pytest.fail("registered"),
                              sleep=lambda s: None, attempts=3) is None
    assert calls == [4242] * 3


def test_the_row_reads_model_context_and_cost_from_the_session_log_and_only_new_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    log = tmp_path / "muse" / "sessions" / "2026" / "11" / "30" / SID / "session.jsonl"
    log.parent.mkdir(parents=True)
    catalog = tmp_path / "muse" / "model-catalog" / "c.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"rows": [{"model_id": "muse-wonder-1.0", "context_limit": 1000, "cost": None}]}))

    def event(prompt):
        return json.dumps({"payload": {"event": {
            "kind": "model_completed", "model": "muse-wonder-1.0", "estimated_prompt_tokens": prompt,
            "usage": {"input_tokens": 1_500_000, "cache_read_tokens": 500_000, "output_tokens": 100_000,
                      "cache_write_tokens": 0}}}}) + "\n"

    log.write_text("not json\n" + event(100))
    model, pct, usd = mc._muse_session_facts(SID)
    assert (model, pct) == ("muse-wonder-1.0", None) and usd == pytest.approx(6.1)
    with log.open("a") as handle:
        handle.write(event(400) + event(900)[:-1])
    assert mc._muse_session_facts(SID)[1:] == (None, pytest.approx(12.2))
    catalog.write_text(json.dumps({"rows": [{"model_id": "muse-wonder-1.0",
                                           "auto_compact_threshold": 500}]}))
    assert mc._muse_session_facts(SID)[1:] == (80.0, pytest.approx(12.2))
    log.write_text(event(50))
    assert mc._muse_session_facts(SID)[1:] == (10.0, pytest.approx(6.1))
    with log.open("a") as handle:
        handle.write(event(750))
    assert mc._muse_session_facts(SID)[1:] == (150.0, pytest.approx(12.2))


def test_a_row_for_this_process_birth_shows_its_registered_address(tmp_path, monkeypatch):
    from coordinator_core.tui_status.session_status import registered_session_owner

    _registry_row(tmp_path, monkeypatch, start_epoch=None)
    store = _store(tmp_path)
    store.publish(registered_session_owner(SID), usage=(_usage(i=M),))
    assert mc.status_row(SID, store) == "repo-muse-ab-1 · unknown · ~$3.00 · wf idle"


def test_a_stale_address_with_the_wrong_birth_shows_unknown(tmp_path, monkeypatch):
    from coordinator_core.tui_status.session_status import SessionOwner

    _registry_row(tmp_path, monkeypatch, start_epoch=None)
    store = _store(tmp_path)
    store.publish(SessionOwner(SID, "gen-1", "repo-muse-ab-1"), usage=(_usage(i=M),))
    path = tmp_path / "settings" / "host-sessions" / "muse" / f"{SID}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "start_epoch": 1_000_000}))
    assert mc.status_row(SID, store) == "unknown · unknown · wf idle"


WF_NAME = "coordinator-engine-run"


def _hook_payload(**over):
    payload = {"session_id": SID, "turn_id": "t-1", "tool_name": "workflow", "cwd": "/repo",
               "tool_input": {"name": WF_NAME, "args": {"ask": "do the thing"}}}
    return {**payload, **over}


class _Submit:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = {"run_id": "run-engine-1"} if reply is None else reply

    def __call__(self, params):
        self.calls.append(params)
        return self.reply


def _lookup(name="repo-muse-ab-1"):
    return lambda sid: {"name": name, "address_version": 1} if sid == SID else None


def _hook(event, payload, tmp_path, submit, lookup=None, store=None):
    return mc.workflow_hook(event, payload, submit=submit, directory=tmp_path / "corr",
                            lookup=lookup or _lookup(), store=store or _store(tmp_path))


def test_a_workflow_launch_submits_one_engine_ask_as_the_registered_session_and_passes_the_run_id_on(tmp_path):
    submit = _Submit()
    out = _hook("PreToolUse", _hook_payload(), tmp_path, submit)["hookSpecificOutput"]
    assert submit.calls == [{"ask": "do the thing", "ask_source": "relayed", "session_id": SID,
                             "caller": "repo-muse-ab-1", "cwd": "/repo", "backend": "muse"}]
    assert out["updatedInput"]["args"] == {"ask": "do the thing", "engine_run_id": "run-engine-1",
                                           "native_session_id": SID}
    assert out["updatedInput"]["name"] == WF_NAME
    assert "run-engine-1" in out["additionalContext"]


def test_a_retried_launch_reuses_the_stored_run_and_submits_nothing(tmp_path):
    submit = _Submit()
    first = _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    again = _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    assert len(submit.calls) == 1 and again == first


def test_the_same_ask_in_another_turn_is_a_new_launch(tmp_path):
    submit = _Submit()
    _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    _hook("PreToolUse", _hook_payload(turn_id="t-2"), tmp_path, submit)
    assert len(submit.calls) == 2


def test_the_correlation_is_on_disk_before_the_hook_returns(tmp_path):
    _hook("PreToolUse", _hook_payload(), tmp_path, _Submit())
    rows = [json.loads(p.read_text()) for p in (tmp_path / "corr" / SID).glob("*.json")]
    assert [(r["session_id"], r["run_id"], r["alias"]) for r in rows] == [(SID, "run-engine-1", "repo-muse-ab-1")]


def test_the_launch_binds_the_run_so_the_status_row_names_the_engine_run(tmp_path, monkeypatch):
    from coordinator_core.tui_status import session_status

    _registry(monkeypatch, {SID: _row()})
    store = _store(tmp_path)
    bound = []
    monkeypatch.setattr(store, "bind_run", lambda owner, root, run_id: bound.append((owner.session_id, run_id)))
    _hook("PreToolUse", _hook_payload(), tmp_path, _Submit(), store=store)
    assert bound == [(SID, "run-engine-1")]
    assert session_status.registered_session_owner(SID).session_id == SID


def test_a_session_without_a_registered_address_submits_nothing_and_says_so(tmp_path):
    submit = _Submit()
    out = _hook("PreToolUse", _hook_payload(), tmp_path, submit, lookup=lambda sid: None)
    assert submit.calls == []
    assert "no registered address" in out["hookSpecificOutput"]["additionalContext"]
    assert "updatedInput" not in out["hookSpecificOutput"]


def test_a_refused_submit_leaves_no_correlation_and_never_denies(tmp_path):
    out = _hook("PreToolUse", _hook_payload(), tmp_path, _Submit({"refused": "bad-request"}))
    assert "bad-request" in out["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert not (tmp_path / "corr" / SID).exists()
    retry = _Submit()
    _hook("PreToolUse", _hook_payload(), tmp_path, retry)
    assert len(retry.calls) == 1


def test_a_long_refusal_is_clipped_to_the_thin_pointer_cap_and_a_short_one_passes_whole(tmp_path):
    long_out = _hook("PreToolUse", _hook_payload(), tmp_path, _Submit({"refused": "x" * 5000}))
    assert len(long_out["hookSpecificOutput"]["additionalContext"].encode("utf-8")) <= 300
    short = _hook("PreToolUse", _hook_payload(turn_id="t-9"), tmp_path / "b", _Submit({"refused": "bad-request"}))
    assert short["hookSpecificOutput"]["additionalContext"] == "coordinator engine run not started: bad-request"


def test_a_launch_without_an_ask_submits_nothing(tmp_path):
    submit = _Submit()
    payload = _hook_payload(tool_input={"name": WF_NAME, "args": {}})
    assert "no args.ask" in _hook("PreToolUse", payload, tmp_path, submit)["hookSpecificOutput"]["additionalContext"]
    assert submit.calls == []


@pytest.mark.parametrize("payload", [
    {"tool_name": "bash"},
    {"tool_input": {"name": "someone-elses-workflow", "args": {"ask": "x"}}},
    {"session_id": 7},
])
def test_any_other_tool_call_is_left_alone(tmp_path, payload):
    submit = _Submit()
    assert _hook("PreToolUse", _hook_payload(**payload), tmp_path, submit) is None
    assert submit.calls == []


@pytest.mark.parametrize("bad", ["../escape", "..", ".", f"{SID}\n", "a/b", "a\\b", ""])
def test_an_unsafe_session_id_never_reaches_a_path_or_the_engine(tmp_path, bad):
    submit = _Submit()
    for event in ("PreToolUse", "PostToolUse"):
        assert _hook(event, _hook_payload(session_id=bad), tmp_path, submit,
                     lookup=lambda sid: {"name": "x", "address_version": 1}) is None
    assert submit.calls == [] and not (tmp_path / "corr").exists() and not (tmp_path / "escape").exists()
    assert mc.status_row(bad, object()) == "unknown · unknown · wf idle"


def test_a_safe_id_is_matched_in_full_and_a_dot_only_name_is_refused():
    assert mc._safe_id(SID) and mc._safe_id("run-1.a_b")
    assert not mc._safe_id(SID + "\n") and not mc._safe_id("..") and not mc._safe_id(None)


def test_identical_launches_without_a_call_id_are_separate_once_the_first_has_ended(tmp_path):
    submit = _Submit()
    bare = _hook_payload(turn_id=None)
    first = _hook("PreToolUse", bare, tmp_path, submit)
    assert _hook("PreToolUse", bare, tmp_path, submit) == first and len(submit.calls) == 1
    _hook("PostToolUse", bare, tmp_path, submit)
    _hook("PreToolUse", bare, tmp_path, submit)
    assert len(submit.calls) == 2


def test_a_launch_with_a_call_id_stays_one_launch_after_its_terminal_callback(tmp_path):
    submit = _Submit()
    _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    _hook("PostToolUse", _hook_payload(), tmp_path, submit)
    _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    assert len(submit.calls) == 1


def test_the_terminal_callback_stamps_the_correlation_and_submits_nothing(tmp_path):
    submit = _Submit()
    _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    landed = _hook_payload(tool_input={"name": WF_NAME, "args": {"ask": "do the thing", "engine_run_id": "run-engine-1"}})
    assert _hook("PostToolUse", landed, tmp_path, submit) is None
    rows = [json.loads(p.read_text()) for p in (tmp_path / "corr" / SID).glob("*.json")]
    assert [r["native_terminal"] for r in rows] == ["completed"] and len(submit.calls) == 1
    failed = _hook_payload(tool_input={"name": WF_NAME, "args": {"ask": "do the thing"}}, tool_response={"is_error": True})
    _hook("PostToolUse", failed, tmp_path, submit)
    assert [json.loads(p.read_text())["native_terminal"] for p in (tmp_path / "corr" / SID).glob("*.json")] == ["failed"]


def test_the_hook_flag_prints_the_rewrite_and_never_resolves_a_binary(monkeypatch, capsys):
    import io

    monkeypatch.setattr(mc, "resolve_muse_binary", lambda *a, **k: pytest.fail("resolved a binary"))
    monkeypatch.setattr(mc, "workflow_hook", lambda event, payload: {"event": event, "sid": payload["session_id"]})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID})))
    assert mc.main([mc.WORKFLOW_HOOK_FLAG, "PreToolUse"], {}, "linux") == 0
    assert json.loads(capsys.readouterr().out) == {"event": "PreToolUse", "sid": SID}


def test_the_hook_flag_swallows_a_broken_payload_and_prints_nothing(monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert mc.main([mc.WORKFLOW_HOOK_FLAG, "PreToolUse"], {}, "linux") == 0
    assert capsys.readouterr().out == ""


def test_engine_submit_reports_an_unreachable_engine_as_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "none"))
    refused = mc.engine_submit({"ask": "x"})["refused"]
    assert refused.startswith("engine route: engine_ask.submit did not run because")
    assert "FileNotFoundError" not in refused and str(tmp_path) not in refused


def test_a_retry_carrying_the_rewritten_args_is_the_same_launch(tmp_path):
    submit = _Submit()
    first = _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    rewritten = first["hookSpecificOutput"]["updatedInput"]
    again = _hook("PreToolUse", _hook_payload(tool_input=rewritten), tmp_path, submit)
    assert len(submit.calls) == 1
    assert again["hookSpecificOutput"]["updatedInput"]["args"]["engine_run_id"] == "run-engine-1"


@pytest.mark.parametrize("response", [
    {"workflowRunId": "wf-9"},
    {"result": {"workflow_run_id": "wf-9"}},
    json.dumps({"workflowRunId": "wf-9"}),
])
def test_the_native_workflow_run_id_is_stored_against_the_engine_run(tmp_path, response):
    submit = _Submit()
    _hook("PreToolUse", _hook_payload(), tmp_path, submit)
    landed = _hook_payload(tool_response=response)
    _hook("PostToolUse", landed, tmp_path, submit)
    rows = [json.loads(p.read_text()) for p in (tmp_path / "corr" / SID).glob("*.json")]
    assert [(r["run_id"], r["native_run_id"]) for r in rows] == [("run-engine-1", "wf-9")]
    assert len(submit.calls) == 1


class _Run:
    def __init__(self, run_id, stage, terminal_outcome=None):
        self.run_id, self.stage, self.terminal_outcome = run_id, stage, terminal_outcome


class _Status:
    def __init__(self, run):
        self.run = run


class _Seq:
    """A store whose read() yields each scripted status in turn, then repeats the last."""

    def __init__(self, *runs):
        self.runs, self.reads = list(runs), 0

    def read(self, sid):
        run = self.runs[min(self.reads, len(self.runs) - 1)]
        self.reads += 1
        return _Status(run)


def test_follow_run_returns_at_once_when_the_stage_already_differs():
    store = _Seq(_Run("r1", "staged"))
    assert mc.follow_run(SID, "r1", "minted", store=store, sleep=lambda s: pytest.fail("slept")) == {
        "run_id": "r1", "stage": "staged", "terminal": ""}


def test_follow_run_waits_for_the_next_stage_and_reports_the_terminal_outcome():
    store = _Seq(_Run("r1", "minted"), _Run("r1", "minted"), _Run("r1", "staged", "landed"))
    ticks = iter(range(100))
    got = mc.follow_run(SID, "r1", "minted", store=store, sleep=lambda s: None, now=lambda: next(ticks))
    assert got == {"run_id": "r1", "stage": "landed", "terminal": "landed"} and store.reads == 3


def test_follow_run_gives_up_at_the_deadline_with_the_unchanged_stage():
    ticks = iter(range(0, 1000, 40))
    got = mc.follow_run(SID, "r1", "minted", store=_Seq(_Run("r1", "minted")), sleep=lambda s: None,
                        now=lambda: next(ticks), wait=90.0)
    assert got == {"run_id": "r1", "stage": "minted", "terminal": ""}


def test_follow_run_never_reports_another_runs_stage_as_this_runs():
    got = mc.follow_run(SID, "r1", "unknown", store=_Seq(_Run("r2", "staged", "landed")), sleep=lambda s: None,
                        now=iter(range(0, 1000, 40)).__next__)
    assert got == {"run_id": "r1", "stage": "unknown", "terminal": ""}
    assert mc.run_state(SID, "r1", _Seq(None))["stage"] == "unknown"


def test_the_follow_run_flag_prints_one_json_line_and_ignores_unsafe_ids(monkeypatch, capsys):
    monkeypatch.setattr(mc, "follow_run", lambda sid, run, after: {"run_id": run, "stage": after, "terminal": ""})
    assert mc.main([mc.FOLLOW_RUN_FLAG, SID, "r1", "staged"], {}, "linux") == 0
    assert json.loads(capsys.readouterr().out) == {"run_id": "r1", "stage": "staged", "terminal": ""}
    monkeypatch.setattr(mc, "resolve_muse_binary", lambda *a, **k: pytest.fail("fell through to launching muse"))
    for bad in ([SID, "r1; rm", "staged"], [SID, "r1"], [SID, "r1", "staged", "extra"], [SID, "r1", "..\n"]):
        assert mc.main([mc.FOLLOW_RUN_FLAG, *bad], {}, "linux") == 2


def _pipe_row(tmp_path, monkeypatch, *, lookups, sizes, lines, **kw):
    """Run row_follow once per scripted step against a pipe standing in for the terminal; returns (reason, bytes)."""
    import os

    r, w = os.pipe()
    os.set_blocking(r, False)
    steps = iter(lookups)
    dims = iter(sizes)
    rendered = iter(lines)
    monkeypatch.setattr(mc, "status_row", lambda sid, store=None: next(rendered))
    spawned = []
    monkeypatch.setattr(mc.subprocess, "Popen", lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    monkeypatch.setattr(mc.subprocess, "run", lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    clock = iter(range(0, 10_000))
    reason = mc.row_follow(SID, w, store=object(), lookup=lambda sid: next(steps), size=lambda: next(dims),
                           sleep=lambda s: None, now=lambda: next(clock) * 0.001, **kw)
    os.close(w)
    out = b""
    while chunk := os.read(r, 65536):
        out += chunk
    os.close(r)
    assert spawned == []
    return reason, out.decode()


def test_the_row_paints_as_a_styled_bar_above_the_footer_between_cursor_save_and_restore(tmp_path, monkeypatch):
    _, out = _pipe_row(tmp_path, monkeypatch, lookups=[{"x": 1}], sizes=[(80, 24)], lines=["repo-muse-ab-1 · ~$1.00"],
                       iterations=1)
    assert out == ("\x1b7\x1b[24;1H\x1b[48;5;236m\x1b[38;5;43m▌\x1b[38;5;252m"
                   + "repo-muse-ab-1 · ~$1.00".ljust(79) + "\x1b[0m\x1b8") and "\x1b[7m" not in out


def test_an_unchanged_line_is_not_repainted_but_a_change_or_a_resize_is(tmp_path, monkeypatch):
    _, out = _pipe_row(tmp_path, monkeypatch, lookups=[{"x": 1}] * 4, sizes=[(80, 24), (80, 24), (80, 24), (60, 10)],
                       lines=["a", "a", "b", "b"], iterations=4)
    assert out.count("\x1b7") == 3
    assert "\x1b[24;1H" in out and "\x1b[10;1H" in out and "b" in out


def test_the_row_is_repainted_on_its_interval_so_a_host_repaint_is_undone(tmp_path, monkeypatch):
    _, out = _pipe_row(tmp_path, monkeypatch, lookups=[{"x": 1}] * 3, sizes=[(80, 24)] * 3, lines=["a"] * 3,
                       iterations=3, repaint=0.0015)
    assert out.count("\x1b7") == 2


def test_a_line_wider_than_the_terminal_is_cut_to_fit(tmp_path, monkeypatch):
    _, out = _pipe_row(tmp_path, monkeypatch, lookups=[{"x": 1}], sizes=[(10, 5)], lines=["0123456789ABCDEF"], iterations=1)
    assert "\x1b[5;1H" in out and "012345" in out and "89ABCDEF" not in out


def test_the_row_ends_and_is_cleared_once_the_registration_is_gone(tmp_path, monkeypatch):
    reason, out = _pipe_row(tmp_path, monkeypatch, lookups=[{"x": 1}, None, None], sizes=[(80, 24)] * 4,
                            lines=["a", "a", "a"], iterations=10)
    assert reason == "ended"
    assert out.endswith("\x1b7\x1b[24;1H\x1b[2K\x1b8")


def test_a_session_that_never_registers_ends_after_the_grace(tmp_path, monkeypatch):
    reason, _ = _pipe_row(tmp_path, monkeypatch, lookups=[None] * 50, sizes=[(80, 24)] * 50, lines=["u"] * 50,
                          iterations=50, grace=0.005)
    assert reason == "ended"


def test_a_session_still_registering_within_the_grace_keeps_the_row_running(tmp_path, monkeypatch):
    reason, _ = _pipe_row(tmp_path, monkeypatch, lookups=[None, None, {"x": 1}], sizes=[(80, 24)] * 3, lines=["u"] * 3,
                          iterations=3, grace=60.0)
    assert reason == "running"


def test_an_unwritable_terminal_ends_the_follower_quietly(tmp_path, monkeypatch):
    import os

    r, w = os.pipe()
    os.close(r)
    monkeypatch.setattr(mc, "status_row", lambda sid, store=None: "a")
    reason = mc.row_follow(SID, w, store=object(), lookup=lambda sid: {"x": 1}, size=lambda: (80, 24),
                           sleep=lambda s: None, iterations=2)
    os.close(w)
    assert reason == "tty-lost"


def test_the_follower_renders_the_same_text_as_the_status_row_flag(tmp_path, monkeypatch):
    import os

    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status.session_status import registered_session_owner

    _registry(monkeypatch, {SID: _row()})
    store = _store(tmp_path)
    store.publish(registered_session_owner(SID), run=SessionRun("run-77", "staged"), usage=(_usage(i=M, o=M),))
    r, w = os.pipe()
    os.set_blocking(r, False)
    mc.row_follow(SID, w, store=store, lookup=lambda sid: {"x": 1}, size=lambda: (120, 30), sleep=lambda s: None,
                  iterations=1)
    os.close(w)
    painted = os.read(r, 65536).decode()
    os.close(r)
    assert mc.status_row(SID, store) == "repo-muse-ab-1 · unknown · ~$18.00 · wf run-77 staged"
    assert mc.status_row(SID, store) in painted and "\x1b[7m" not in painted


def test_paint_row_owns_the_last_row_and_never_touches_the_scroll_region():
    import os

    r, w = os.pipe()
    mc.paint_row(w, "alias · model · █░░░░ 10% ctx · ~$1.00", 30, 80)
    os.close(w)
    painted = os.read(r, 65536).decode()
    os.close(r)
    assert "\x1b[30;1H" in painted
    assert "\x1b[1;29r" not in painted and "\x1b[7m" not in painted
    assert "alias · model · █░░░░ 10% ctx · ~$1.00" in painted


def test_the_session_start_hook_starts_one_follower_per_session(tmp_path):
    spawned = []
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="linux",
                        alive=lambda pidfile, sid: False) is True
    assert spawned == [SID]
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="linux",
                        alive=lambda pidfile, sid: True) is False
    assert spawned == [SID]


def test_the_session_start_hook_starts_a_follower_on_win32_too(tmp_path):
    spawned = []
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="win32",
                        alive=lambda pidfile, sid: False) is True
    assert spawned == [SID]


def test_the_win32_follower_inherits_the_console_and_is_not_spawned_without_one(monkeypatch):
    popen = []
    monkeypatch.setattr(mc.sys, "platform", "win32")
    monkeypatch.setattr(mc.subprocess, "Popen", lambda *a, **k: popen.append(k))
    monkeypatch.setattr(mc, "_has_console", lambda: False)
    mc._spawn_follower(SID)
    assert popen == []
    monkeypatch.setattr(mc, "_has_console", lambda: True)
    mc._spawn_follower(SID)
    assert popen[0]["creationflags"] == 0


def test_the_posix_follower_is_spawned_without_a_console_of_its_own(monkeypatch):
    popen = []
    monkeypatch.setattr(mc.sys, "platform", "linux")
    monkeypatch.setattr(mc.subprocess, "Popen", lambda *a, **k: popen.append(k))
    monkeypatch.setattr(mc, "_has_console", lambda: pytest.fail("posix probed a console"))
    mc._spawn_follower(SID)
    assert popen[0]["creationflags"] == getattr(mc.subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.parametrize("payload,platform", [
    ({"session_id": 7}, "linux"),
    ({"session_id": "a b"}, "linux"),
    ({}, "linux"),
])
def test_the_session_start_hook_starts_nothing_without_a_usable_session(tmp_path, payload, platform):
    spawned = []
    assert mc.start_row(payload, directory=tmp_path, spawn=spawned.append, platform=platform,
                        alive=lambda pidfile, sid: False) is False
    assert spawned == []


def test_the_follower_pidfile_names_a_live_follower_of_that_session_only(tmp_path):
    import os
    import subprocess
    import sys

    pidfile = tmp_path / f"{SID}.pid"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", mc.ROW_FOLLOW_FLAG, SID])
    try:
        pidfile.write_text(str(child.pid))
        assert mc._follower_alive(pidfile, SID) is True
        assert mc._follower_alive(pidfile, "other-session") is False
        pidfile.write_text(str(os.getpid()))
        assert mc._follower_alive(pidfile, SID) is False
    finally:
        child.kill()
        child.wait()
    assert mc._follower_alive(pidfile, SID) is False


def test_a_live_follower_is_recognised_without_psutil_and_a_dead_pid_is_not(tmp_path, monkeypatch):
    import subprocess
    import sys

    pidfile = tmp_path / f"{SID}.pid"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", mc.ROW_FOLLOW_FLAG, SID])
    try:
        pidfile.write_text(str(child.pid))
        with monkeypatch.context() as m:
            m.setitem(sys.modules, "psutil", None)
            assert mc._follower_alive(pidfile, SID) is True
    finally:
        child.kill()
        child.wait()
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "psutil", None)
        assert mc._follower_alive(pidfile, SID) is False


def test_the_follower_claim_is_atomic_and_yields_only_to_a_live_follower(tmp_path):
    import os
    import subprocess
    import sys

    pidfile = tmp_path / "rows" / f"{SID}.pid"
    pidfile.parent.mkdir()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", mc.ROW_FOLLOW_FLAG, SID])
    try:
        pidfile.write_text(str(child.pid))
        assert mc._claim_pidfile(pidfile, SID) is False and pidfile.read_text() == str(child.pid)
    finally:
        child.kill()
        child.wait()
    assert mc._claim_pidfile(pidfile, SID) is True and pidfile.read_text() == str(os.getpid())
    assert mc._claim_pidfile(pidfile, SID) is True
    assert [p.name for p in pidfile.parent.iterdir()] == [pidfile.name]


def test_a_second_follower_for_a_live_session_exits_without_touching_the_first_claim(tmp_path, monkeypatch):
    import os

    r, w = os.pipe()
    monkeypatch.setattr(mc, "_open_terminal", lambda: w)
    monkeypatch.setattr(mc, "_follower_alive", lambda pidfile, sid: False)
    monkeypatch.setattr(mc, "_claim_pidfile", lambda pidfile, sid: False)
    monkeypatch.setattr(mc, "row_follow", lambda *a, **k: pytest.fail("ran a second follower"))
    pidfile = tmp_path / f"{SID}.pid"
    pidfile.write_text("4242")
    assert mc._run_follower(SID, tmp_path) == 0
    assert pidfile.read_text() == "4242"
    os.close(r)


def test_the_row_start_flag_reads_the_payload_and_never_resolves_a_binary(monkeypatch):
    import io

    started = []
    monkeypatch.setattr(mc, "resolve_muse_binary", lambda *a, **k: pytest.fail("resolved a binary"))
    monkeypatch.setattr(mc, "start_row", lambda payload: started.append(payload["session_id"]))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": SID})))
    assert mc.main([mc.ROW_START_FLAG], {}, "linux") == 0
    assert started == [SID]
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert mc.main([mc.ROW_START_FLAG], {}, "linux") == 0


def test_the_follower_without_a_controlling_terminal_exits_quietly_and_claims_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(mc.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("no tty")))
    assert mc._run_follower(SID, tmp_path) == 0
    assert not list(tmp_path.glob("*.pid"))


def _trust(tmp_path, projects):
    (tmp_path / "muse").mkdir(exist_ok=True)
    (tmp_path / "muse" / "trust.json").write_text(json.dumps({"schema_version": 1, "projects": projects}))
    return {"XDG_CONFIG_HOME": str(tmp_path)}


def test_an_untrusted_workspace_prints_one_line_and_a_trusted_one_prints_nothing(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    env = _trust(tmp_path, {str(work): {"decision": "trusted"}})
    assert mc.untrusted_workspace_line(str(work), env, "linux") is None
    assert mc.untrusted_workspace_line(str(work / "sub"), env, "linux") is None
    other = tmp_path / "other"
    other.mkdir()
    line = mc.untrusted_workspace_line(str(other), env, "linux")
    assert line and "\n" not in line and "Muse will ask" in line and str(other) in line


@pytest.mark.parametrize("projects", [{}, {"X": {"decision": "declined"}}])
def test_a_workspace_without_a_trusted_decision_is_untrusted(tmp_path, projects):
    work = tmp_path / "work"
    work.mkdir()
    env = _trust(tmp_path, {**projects, str(work): {"decision": "declined"}})
    assert mc.untrusted_workspace_line(str(work), env, "linux")


def test_a_missing_or_unreadable_trust_file_is_untrusted_and_nothing_is_written(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert mc.untrusted_workspace_line(str(tmp_path), env, "linux")
    assert not (tmp_path / "muse" / "trust.json").exists()
    (tmp_path / "muse").mkdir()
    (tmp_path / "muse" / "trust.json").write_text("not json")
    assert mc.untrusted_workspace_line(str(tmp_path), env, "linux")
    assert (tmp_path / "muse" / "trust.json").read_text() == "not json"


def test_the_launch_prints_the_untrusted_line_to_stderr_then_execs(tmp_path, monkeypatch, capsys):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    seen = {}
    monkeypatch.setattr(mc.os, "execv", lambda path, argv: seen.update(path=path))
    monkeypatch.chdir(tmp_path)
    mc.main([], {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "PATH": ""}, "linux")
    err = capsys.readouterr().err
    assert seen["path"] == muse and err.count("\n") == 1 and "not trusted by Muse" in err


def test_a_trusted_launch_prints_nothing(tmp_path, monkeypatch, capsys):
    _touch(tmp_path / ".local" / "bin" / "muse")
    env = _trust(tmp_path, {str(tmp_path): {"decision": "trusted"}})
    monkeypatch.setattr(mc.os, "execv", lambda path, argv: None)
    monkeypatch.chdir(tmp_path)
    mc.main([], {"HOME": str(tmp_path), "PATH": "", **env}, "linux")
    assert capsys.readouterr().err == ""


def test_a_session_that_registers_after_the_grace_is_still_waited_for_while_the_host_lives(tmp_path, monkeypatch):
    reason, _ = _pipe_row(tmp_path, monkeypatch, lookups=[None] * 50, sizes=[(80, 24)] * 50, lines=["u"] * 50,
                          iterations=50, grace=0.005, host_alive=lambda: True)
    assert reason == "running"


def test_a_host_that_died_before_registering_ends_the_row_after_the_grace(tmp_path, monkeypatch):
    reason, _ = _pipe_row(tmp_path, monkeypatch, lookups=[None] * 50, sizes=[(80, 24)] * 50, lines=["u"] * 50,
                          iterations=50, grace=0.005, host_alive=lambda: False)
    assert reason == "ended"


def test_the_follower_flag_takes_an_optional_host_pid_and_rejects_a_non_numeric_one(monkeypatch):
    got = []
    monkeypatch.setattr(mc, "_run_follower", lambda sid, directory=None, host_pid=None: got.append((sid, host_pid)) or 0)
    assert mc.main([mc.ROW_FOLLOW_FLAG, SID, "123"], {}, "linux") == 0
    assert mc.main([mc.ROW_FOLLOW_FLAG, SID], {}, "linux") == 0
    assert got == [(SID, 123), (SID, None)]
    monkeypatch.setattr(mc, "resolve_muse_binary", lambda *a, **k: mc.Resolution(None, None, ()))
    assert mc.main([mc.ROW_FOLLOW_FLAG, SID, "x"], {}, "linux") == 2


def test_the_spawned_follower_carries_the_muse_pid_it_was_started_under(monkeypatch):
    popen = []
    monkeypatch.setattr(mc.sys, "platform", "linux")
    monkeypatch.setattr(mc, "_host_pid", lambda: 777)
    monkeypatch.setattr(mc.subprocess, "Popen", lambda argv, **k: popen.append(argv))
    mc._spawn_follower(SID)
    assert popen[0][-2:] == [SID, "777"]
    monkeypatch.setattr(mc, "_host_pid", lambda: None)
    mc._spawn_follower(SID)
    assert popen[1][-1] == SID


_PTY_DRIVER = """
import sys
sys.path.insert(0, sys.argv[1])
from _unimatrix import pty_bar
print("CODE", pty_bar.run_with_bar([sys.executable, "-c", sys.argv[2]], lambda pid: "bar"), flush=True)
"""


def _drive_pty(child, typed=b"", until=rb"CODE \S+\s", limit=20.0):
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = {k: v for k, v in os.environ.items() if k not in ("LINES", "COLUMNS")}
    proc = subprocess.Popen([sys.executable, "-c", _PTY_DRIVER, str(BIN.parent), child], stdin=slave, stdout=slave,
                            stderr=slave, env=env)
    os.close(slave)
    seen, end = b"", time.monotonic() + limit
    try:
        while time.monotonic() < end and not re.search(until, seen):
            if select.select([master], [], [], 0.2)[0]:
                try:
                    seen += os.read(master, 65536)
                except OSError:
                    break
            if typed and b"READY" in seen:
                while typed:
                    typed = typed[os.write(master, typed[:512]):]
                    if select.select([master], [], [], 0)[0]:
                        seen += os.read(master, 65536)
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
    return seen


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the pty proxy is POSIX only")


@_POSIX
def test_the_proxied_host_sees_one_row_fewer_and_its_exit_code_comes_back():
    seen = _drive_pty("import os,sys; print('ROWS', os.get_terminal_size(1).lines); sys.exit(7)")
    assert b"ROWS 23" in seen and b"CODE 7" in seen


@_POSIX
def test_a_large_paste_and_large_output_pass_through_whole():
    child = ("import sys,tty; tty.setraw(0); print('READY', flush=True); n=0\n"
             "while n < 60000:\n d=sys.stdin.buffer.raw.read(4096); n+=len(d)\n"
             "sys.stdout.write('y'*100000); print('GOT', n, flush=True)")
    seen = _drive_pty(child, typed=b"x" * 60000)
    assert b"GOT 60000" in seen and seen.count(b"y") >= 100000 and b"CODE 0" in seen


@_POSIX
def test_a_background_process_holding_the_terminal_does_not_keep_the_launch_open():
    child = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(8)'])"
    import time

    began = time.monotonic()
    seen = _drive_pty(child, limit=6.0)
    assert b"CODE 0" in seen and time.monotonic() - began < 6.0


def test_a_launch_without_a_terminal_is_not_proxied(monkeypatch):
    monkeypatch.setattr(mc.subprocess, "Popen", lambda *a, **k: pytest.fail("started a child"))
    assert mc.pty_bar.run_with_bar(["muse"], lambda pid: "bar") is None


def test_muse_has_no_relay_of_its_own():
    assert not hasattr(mc, "run_pty") and not hasattr(mc, "_write_all")
    assert mc.paint_row is mc.pty_bar.paint_row


def _posix_launch(tmp_path, monkeypatch, relay):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    execed = []
    monkeypatch.setattr(mc.os, "execv", lambda path, argv: execed.append(path))
    monkeypatch.setattr(mc.pty_bar, "run_with_bar", relay)
    monkeypatch.chdir(tmp_path)
    return muse, execed


def test_a_posix_launch_runs_under_the_shared_relay_and_returns_its_exit_code(tmp_path, monkeypatch):
    calls = []
    muse, execed = _posix_launch(tmp_path, monkeypatch, lambda command, line_for, **k: calls.append((command, line_for)) or 5)
    assert mc.main(["--model", "x"], {"HOME": str(tmp_path), "PATH": ""}, "linux") == 5
    assert calls[0][0] == [muse, "--contributor-mode", "off", "--model", "x"] and execed == []


def test_the_relay_paints_the_status_row_of_the_registered_muse_session(tmp_path, monkeypatch):
    calls = []
    _posix_launch(tmp_path, monkeypatch, lambda command, line_for, **k: calls.append(line_for) or 0)
    seen = []
    monkeypatch.setattr(mc.status_bar_line, "line_for_pid",
                        lambda vendor, pid, render=None: seen.append((vendor, pid, render)) or "line")
    mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux")
    assert calls[0](4242) == "line" and seen == [("muse", 4242, mc.status_row)]


def test_a_declined_relay_keeps_the_exec_path(tmp_path, monkeypatch):
    muse, execed = _posix_launch(tmp_path, monkeypatch, lambda command, line_for, **k: None)
    mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux")
    assert execed == [muse]


def test_the_launch_forgets_an_inherited_bar_ownership_mark(tmp_path, monkeypatch):
    monkeypatch.setenv(mc.pty_bar.OWNED_ENV, "1")
    _posix_launch(tmp_path, monkeypatch, lambda command, line_for, **k: 0)
    mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux")
    assert mc.pty_bar.OWNED_ENV not in os.environ


@pytest.mark.parametrize("result", [None, 0, 7, OSError("relay setup")])
def test_windows_relay_lifecycle(tmp_path, monkeypatch, result):
    from _unimatrix import conpty_bar

    binary = _touch(tmp_path / "Programs" / "muse" / "muse.exe")
    env = {"MUSE_BIN": binary, "PATH": ""}
    events = []

    def relay(argv, line_for, *, on_start):
        events.append(("relay", argv[0]))
        if isinstance(result, OSError):
            raise result
        return result

    monkeypatch.setattr(mc.pty_bar, "run_with_bar", lambda *a, **k: pytest.fail("POSIX relay"))
    monkeypatch.setattr(conpty_bar, "run_with_bar", relay)
    monkeypatch.setattr(mc.subprocess, "call", lambda argv, **k: events.append(("direct", argv[0])) or 4)
    assert mc.main(["--dry-run"], env, "win32") == 0
    assert events == []
    if isinstance(result, OSError):
        with pytest.raises(OSError, match="relay setup"):
            mc.main([], env, "win32")
    else:
        assert mc.main([], env, "win32") == (4 if result is None else result)
    assert events == [("relay", binary)] + ([("direct", binary)] if result is None else [])


def test_windows_batch_shim_keeps_the_session_start_follower_path(tmp_path, monkeypatch):
    from _unimatrix import conpty_bar

    command = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    monkeypatch.setattr(conpty_bar, "run_with_bar", lambda *a, **k: pytest.fail("batch shim passed to CreateProcessW"))
    seen = []
    monkeypatch.setattr(mc.subprocess, "call", lambda argv, **kw: seen.append((argv[0], kw)) or 4)
    assert mc.main([], {"LOCALAPPDATA": str(tmp_path), "PATH": ""}, "win32") == 4
    assert seen == [(command, {"creationflags": 0})]


def test_the_follower_is_suppressed_under_either_relay(tmp_path, monkeypatch):
    monkeypatch.setenv(mc.pty_bar.OWNED_ENV, "1")
    spawned = []
    never = lambda pidfile, sid: False
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="linux", alive=never) is False
    assert spawned == []
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="win32", alive=never) is False
    monkeypatch.delenv(mc.pty_bar.OWNED_ENV)
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="linux", alive=never) is True
    assert spawned == [SID]


def test_no_follower_starts_under_the_relay_even_when_the_hook_env_lacks_the_ownership_mark(tmp_path, monkeypatch):
    import psutil

    monkeypatch.delenv(mc.pty_bar.OWNED_ENV, raising=False)
    spawned = []
    never = lambda pidfile, sid: False
    parent = psutil.Process().parent()
    launch = lambda: mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="linux", alive=never)
    assert launch() is True
    mc._relay_marker(parent.pid, tmp_path).write_text(repr(parent.create_time() + 5))
    assert launch() is True
    mc._relay_marker(parent.pid, tmp_path).write_text(repr(parent.create_time()))
    assert launch() is False
    assert mc.start_row({"session_id": SID}, directory=tmp_path, spawn=spawned.append, platform="win32", alive=never) is False
    assert spawned == [SID, SID]


def test_the_launch_marks_the_relay_child_and_clears_the_mark_on_exit(tmp_path, monkeypatch):
    import subprocess as sp

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    child = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    seen = []

    def relay(command, line_for, on_start=None, **k):
        on_start(child)
        seen.append(mc._relay_marker(child.pid).exists())
        return 0

    try:
        _posix_launch(tmp_path, monkeypatch, relay)
        assert mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux") == 0
        assert seen == [True] and not mc._relay_marker(child.pid).exists()
    finally:
        child.kill()
        child.wait()


def test_a_session_start_payload_alone_produces_a_roster_row(tmp_path, monkeypatch):
    import uuid

    sys.path.insert(0, str(BIN.parent))
    from _unimatrix.adapters import muse

    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={os.getpid()}"}))
    monkeypatch.setenv("MUSE_BIN", sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, json.dumps({"sessions": [{"sessionId": sid, "openedBy": "tui"}]})))
    assert muse.discover_peers() == []
    muse.handle_hook({"hook_event_name": "SessionStart", "session_id": sid}, lambda out: None)
    assert [row["target"] for row in muse.discover_peers()] == [sid]


def test_a_missing_unimatrix_package_does_not_stop_the_module_loading(monkeypatch):
    monkeypatch.setitem(sys.modules, "_unimatrix", None)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.pty_bar is None


def _compact(monkeypatch, tmp_path, facts, *, name="muse-ab-1", columns=None):
    from coordinator_core.tui_status import fields

    monkeypatch.setattr(fields, "resolve_name", lambda vendor, ids: name)
    monkeypatch.setattr(fields, "terminal_columns", lambda: columns)
    return mc.status_row(SID, _store(tmp_path), facts=facts, compact=True)


def test_compact_row_carries_the_published_name_context_and_spend(tmp_path, monkeypatch):
    row = _compact(monkeypatch, tmp_path, lambda sid: ("muse-wonder-1.0", 54.0, 117.41))
    assert row == "muse-ab-1 · muse-wonder-1.0 · ▰▰▰▱▱ 54% ctx · ~$117.41 · wf idle"


def test_compact_row_keeps_explicit_unknowns_and_omits_an_unpublished_name(tmp_path, monkeypatch):
    assert _compact(monkeypatch, tmp_path, lambda sid: (None, None, None)) == "muse-ab-1 · unknown · unknown · wf idle"
    assert _compact(monkeypatch, tmp_path, lambda sid: (None, None, 2.5), name=None) == "unknown · ~$2.50 · wf idle"


def test_compact_row_budgets_one_column_for_the_relay_marker(tmp_path, monkeypatch):
    wide = _compact(monkeypatch, tmp_path, lambda sid: (None, 54.0, 117.41))
    narrow = _compact(monkeypatch, tmp_path, lambda sid: (None, 54.0, 117.41), columns=len(wide))
    assert len(narrow) <= len(wide) - 1 and "~$117.41" in narrow and "muse-ab-1" in narrow


def test_status_row_never_raises_when_the_render_import_fails(monkeypatch):
    def boom():
        raise ImportError("no engine")

    monkeypatch.setattr(mc, "_engine_root", boom)
    assert mc.status_row(SID, store=None, facts=lambda sid: (None, None, None)) == "unknown · unknown · unknown"


def test_the_row_is_the_shared_model_rendered_for_the_muse_family(tmp_path, monkeypatch):
    from coordinator_core.tui_status.model import StatusModel, render

    facts = lambda sid: ("muse-wonder-1.0", 54.0, 117.41)
    row = _compact(monkeypatch, tmp_path, facts)
    expected = render(StatusModel(name="muse-ab-1", context_pct=54.0, usd=117.41, model="muse-wonder-1.0"),
                      family="muse", reserve=1)
    assert row == expected
    assert mc.status_row(SID, _store(tmp_path), facts=facts, compact=False) == row


def test_reference_model_equals_the_conformance_reference():
    from coordinator_core.tui_status.model import REFERENCE

    assert mc.reference_model() == REFERENCE
