"""Tests for coordinator_core.install.owned_service_lifecycle, per platform via injected spawn."""

from __future__ import annotations

import io
import json
import plistlib
import subprocess

import pytest

from coordinator_core.install import owned_service_lifecycle as lc
from coordinator_core.install.owned_services import OwnedService
from coordinator_core.install.settings_home_cutover import SETTINGS_DIR_NAME, CutoverError, Ctx


class Box:
    def __init__(self, tmp_path, platform, rc=None, live=(), stubborn=()):
        self.calls = []
        self.rc = rc or {}
        self.live = set(live)
        self.stubborn = set(stubborn)
        self.signals = []
        self.now = 0.0

        def run(argv, env=None, timeout=30):
            self.calls.append(list(argv))
            for prefix, code in self.rc.items():
                if " ".join(argv).startswith(prefix):
                    return subprocess.CompletedProcess(argv, code, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        def alive(ctx, pids):
            return [p for p in pids if p in self.live]

        def sig(ctx, pid, name):
            self.signals.append((pid, name))
            if name == "KILL" or pid not in self.stubborn:
                self.live.discard(pid)

        def sleep(s):
            self.now += s

        self.ctx = Ctx(
            base=tmp_path, env={}, platform=platform, out=io.StringIO(), run=run, uid=501,
            hooks={"alive": alive, "signal": sig, "sleep": sleep}, clock=lambda: self.now,
        )
        self.ctx.journal_dir.mkdir(parents=True, exist_ok=True)


def _journal():
    return {"version": 1, "status": "started", "files": [], "values": [], "agents": [], "setaside": [], "projects": []}


def _svc(kind, label, definition, pids=()):
    return OwnedService(kind, label, (), definition, tuple(pids))


def _procs(pids, definition):
    return [OwnedService("process", f"pid {p}", ("x",), definition, (p,)) for p in pids]


def test_launchd_stop_journals_agent_and_kills_pids(tmp_path):
    box = Box(tmp_path, "darwin", live={859, 860})
    j = _journal()
    plist = str(tmp_path / "Library/LaunchAgents/com.project-rag.daemon.plist")
    services = [_svc("launchd", "com.project-rag.daemon", plist, (859, 860))] + _procs((859, 860), plist)
    lc.stop_owned(box.ctx, j, services)
    assert ["launchctl", "bootout", "gui/501/com.project-rag.daemon"] in box.calls
    entry = [a for a in j["agents"] if a["kind"] == "launchd"][0]
    assert entry == {"kind": "launchd", "label": "com.project-rag.daemon", "plist": plist,
                     "booted_out": True, "owned": True}
    assert {s[0] for s in box.signals} == {859, 860}
    assert all(name == "TERM" for _, name in box.signals)
    assert json.loads(next(box.ctx.journal_dir.glob("*.json")).read_text())["agents"] == j["agents"]


def test_systemd_stop_and_start(tmp_path):
    box = Box(tmp_path, "linux")
    j = _journal()
    unit = tmp_path / ".config/systemd/user/unimatrix-roster.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart=/usr/bin/python {tmp_path}/{SETTINGS_DIR_NAME}/unimatrix-roster.py\n")
    lc.stop_owned(box.ctx, j, [_svc("systemd", "unimatrix-roster.service", str(unit))])
    assert ["systemctl", "--user", "stop", "unimatrix-roster.service"] in box.calls
    assert j["agents"][0]["booted_out"] is True
    lc.start_owned(box.ctx, j)
    assert box.calls[-2:] == [["systemctl", "--user", "daemon-reload"],
                              ["systemctl", "--user", "start", "unimatrix-roster.service"]]


def test_schtask_end_and_run(tmp_path):
    box = Box(tmp_path, "win32", live={7})
    j = _journal()
    lc.stop_owned(box.ctx, j, [_svc("schtask", "UnimatrixMirror", "UnimatrixMirror", (7,))] + _procs((7,), "UnimatrixMirror"))
    assert ["schtasks", "/End", "/TN", "UnimatrixMirror"] in box.calls
    assert j["agents"][0] == {"kind": "schtask", "task": "UnimatrixMirror", "booted_out": True, "owned": True}
    lc.start_owned(box.ctx, j)
    assert box.calls[-1] == ["schtasks", "/Run", "/TN", "UnimatrixMirror"]


def test_schtask_run_failure_raises(tmp_path):
    box = Box(tmp_path, "win32", rc={"schtasks /Run": 1})
    j = _journal()
    j["agents"].append({"kind": "schtask", "task": "T", "booted_out": True, "owned": True})
    with pytest.raises(CutoverError):
        lc.start_owned(box.ctx, j)


def test_windows_process_stop_uses_taskkill_tree(tmp_path):
    box = Box(tmp_path, "win32")
    box.ctx.hooks.pop("signal")
    state = {"live": {9}}
    box.ctx.hooks["alive"] = lambda ctx, pids: [p for p in pids if p in state["live"]]
    orig = box.ctx.run

    def run(argv, env=None, timeout=30):
        if argv[0] == "taskkill":
            state["live"].clear()
        return orig(argv, env=env, timeout=timeout)

    box.ctx.run = run
    lc.stop_owned(box.ctx, _journal(), _procs((9,), "T"))
    assert ["taskkill", "/PID", "9", "/T"] in box.calls


def test_stubborn_pid_is_killed_after_term(tmp_path):
    box = Box(tmp_path, "darwin", live={5}, stubborn={5})
    lc.stop_owned(box.ctx, _journal(), _procs((5,), "p"))
    assert box.signals == [(5, "TERM"), (5, "KILL")]
    assert box.now <= lc.TERM_WAIT_S + lc.KILL_WAIT_S + 0.05


def test_survivor_of_kill_raises_within_the_bound(tmp_path):
    box = Box(tmp_path, "darwin", live={5})
    box.ctx.hooks["signal"] = lambda ctx, pid, name: box.signals.append((pid, name))
    with pytest.raises(CutoverError, match="survived"):
        lc.stop_owned(box.ctx, _journal(), _procs((5,), "p"))
    assert box.signals == [(5, "TERM"), (5, "KILL")]
    assert box.now <= lc.TERM_WAIT_S + lc.KILL_WAIT_S + 0.1


def test_existing_quiesce_entry_is_marked_owned_not_duplicated(tmp_path):
    box = Box(tmp_path, "darwin")
    j = _journal()
    j["agents"].append({"kind": "launchd", "label": "L", "plist": "/p", "booted_out": True})
    lc.stop_owned(box.ctx, j, [_svc("launchd", "L", "/p")])
    assert len(j["agents"]) == 1 and j["agents"][0]["owned"] is True


def _plist(tmp_path, label, text):
    path = tmp_path / "Library/LaunchAgents" / f"{label}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/sh", "-c", text]}))
    return path


def test_start_launchd_from_rewritten_plist_and_loaded_label_is_success(tmp_path):
    box = Box(tmp_path, "darwin", rc={"launchctl bootstrap": 5})
    path = _plist(tmp_path, "com.x.unimatrix", f"exec {tmp_path}/{SETTINGS_DIR_NAME}/unimatrix-a.py")
    j = _journal()
    j["agents"].append({"kind": "launchd", "label": "com.x.unimatrix", "plist": str(path), "booted_out": True, "owned": True})
    lc.start_owned(box.ctx, j)
    assert ["launchctl", "bootstrap", "gui/501", str(path)] in box.calls
    assert ["launchctl", "print", "gui/501/com.x.unimatrix"] in box.calls


def test_start_refuses_a_definition_still_naming_the_old_home(tmp_path):
    box = Box(tmp_path, "darwin")
    path = _plist(tmp_path, "com.x.unimatrix", f"exec {box.ctx.old}/unimatrix-a.py")
    j = _journal()
    j["agents"].append({"kind": "launchd", "label": "com.x.unimatrix", "plist": str(path), "booted_out": True, "owned": True})
    with pytest.raises(CutoverError, match="still names"):
        lc.start_owned(box.ctx, j)
    assert not [c for c in box.calls if c[:2] == ["launchctl", "bootstrap"]]


def test_start_skips_entries_not_stopped_or_not_owned(tmp_path):
    box = Box(tmp_path, "linux")
    j = _journal()
    j["agents"] += [
        {"kind": "systemd", "unit": "a.service", "booted_out": False, "owned": True},
        {"kind": "systemd", "unit": "b.service", "booted_out": True},
        {"kind": "process", "pid": 3, "booted_out": False, "owned": True},
    ]
    lc.start_owned(box.ctx, j)
    assert box.calls == []


def test_undo_owned_stops_restores_then_starts_from_old_home(tmp_path):
    box = Box(tmp_path, "darwin")
    path = _plist(tmp_path, "com.x.unimatrix", f"exec {tmp_path}/{SETTINGS_DIR_NAME}/unimatrix-a.py")
    j = _journal()
    j["agents"].append({"kind": "launchd", "label": "com.x.unimatrix", "plist": str(path), "booted_out": True, "owned": True})
    order = []
    old_text = f"exec {box.ctx.old}/unimatrix-a.py"

    def restore():
        order.append(("restore", len(box.calls)))
        _plist(tmp_path, "com.x.unimatrix", old_text)

    lc.undo_owned(box.ctx, j, restore)
    assert box.calls[0] == ["launchctl", "bootout", "gui/501/com.x.unimatrix"]
    assert order == [("restore", 1)]
    assert box.calls[1] == ["launchctl", "bootstrap", "gui/501", str(path)]
    assert str(box.ctx.old) in plistlib.loads(path.read_bytes())["ProgramArguments"][2]


def test_undo_owned_schtask_and_systemd(tmp_path):
    box = Box(tmp_path, "linux")
    j = _journal()
    j["agents"] += [
        {"kind": "systemd", "unit": "u.service", "booted_out": True, "owned": True},
        {"kind": "schtask", "task": "T", "booted_out": True, "owned": True},
    ]
    lc.undo_owned(box.ctx, j)
    assert box.calls[:2] == [["systemctl", "--user", "stop", "u.service"], ["schtasks", "/End", "/TN", "T"]]
    assert ["systemctl", "--user", "start", "u.service"] in box.calls
    assert box.calls[-1] == ["schtasks", "/Run", "/TN", "T"]


def _lifecycle_procs(pids, lifecycle):
    return [OwnedService("process", f"pid {p}", ("x",), "", (p,), lifecycle) for p in pids]


def test_transient_exiting_within_the_bound_is_not_signalled(tmp_path):
    box = Box(tmp_path, "darwin", live={7})
    polls = []

    def sleep(s):
        box.now += s
        polls.append(s)
        if box.now >= 3.0:
            box.live.discard(7)

    box.ctx.hooks["sleep"] = sleep
    lc.stop_owned(box.ctx, _journal(), _lifecycle_procs((7,), "transient"))
    assert box.signals == []
    assert polls and box.now < lc.TRANSIENT_WAIT_S


def test_transient_survivor_is_stopped_after_the_wait(tmp_path):
    box = Box(tmp_path, "darwin", live={7})
    lc.stop_owned(box.ctx, _journal(), _lifecycle_procs((7,), "transient"))
    assert box.signals == [(7, "TERM")]
    assert box.now >= lc.TRANSIENT_WAIT_S


def test_on_demand_pid_is_stopped_without_the_transient_wait(tmp_path):
    box = Box(tmp_path, "darwin", live={8}, stubborn={8})
    lc.stop_owned(box.ctx, _journal(), _lifecycle_procs((8,), "on-demand"))
    assert box.signals == [(8, "TERM"), (8, "KILL")]
    assert box.now < lc.TRANSIENT_WAIT_S


def test_stuck_transient_raises_cutover_error(tmp_path):
    box = Box(tmp_path, "darwin", live={7})
    box.ctx.hooks["signal"] = lambda ctx, pid, name: box.signals.append((pid, name))
    with pytest.raises(CutoverError, match="survived"):
        lc.stop_owned(box.ctx, _journal(), _lifecycle_procs((7,), "transient"))
    assert box.signals == [(7, "TERM"), (7, "KILL")]


def test_lifecycle_processes_run_no_definition_command_and_journal_no_relaunch(tmp_path):
    box = Box(tmp_path, "darwin", live={7, 8})
    j = _journal()
    services = _lifecycle_procs((7,), "transient") + _lifecycle_procs((8,), "on-demand")
    lc.stop_owned(box.ctx, j, services)
    assert box.calls == []
    assert [a["kind"] for a in j["agents"]] == ["process", "process"]
    assert all(a["owned"] and not a["booted_out"] for a in j["agents"])
    lc.start_owned(box.ctx, j)
    lc.undo_owned(box.ctx, j)
    assert box.calls == []
    assert not any("would start" in line for line in lc.plan_owned(services))


def test_plan_owned_lifecycle_lines(tmp_path):
    services = _lifecycle_procs((7,), "on-demand") + _lifecycle_procs((8,), "transient")
    assert lc.plan_owned(services) == [
        "would stop pid 7 (on-demand, respawns from the new home)",
        "would wait out pid 8 (transient child)",
    ]


def test_plan_owned_lines(tmp_path):
    services = [_svc("launchd", "L", "/p", (1,))] + _procs((1,), "/p")
    lines = lc.plan_owned(services)
    assert "would stop launchd L" in lines
    assert "would stop pid 1 (started by /p)" in lines
    assert "would start launchd L from the new home" in lines
