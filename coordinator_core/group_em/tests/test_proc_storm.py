"""Tests for the Windows process-storm sampler; all but one run on any OS through `readers`."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from coordinator_core.group_em import proc_storm

_S = 10_000_000  # 100 ns ticks per second


class Box:
    """A scripted box: `procs` maps pid -> dict(start, end, cpu, ppid, image, cmd, openable)."""

    def __init__(self, procs, *, linger=(), poll_cost=0.0):
        self.procs = procs
        self.linger = set(linger)
        self.poll_cost = poll_cost
        self.now = 0.0
        self.cpu = 0.0
        self.opened: list = []
        self.closed: list = []
        self.sleeps: list = []
        self.sys = [(0, 0, 0), (8 * _S, 9 * _S, 3 * _S)]  # busy 4 s, kernel 1 s

    def table(self):
        self.cpu += self.poll_cost
        rows = []
        for pid, p in self.procs.items():
            start, end = p.get("start", -1.0), p.get("end")
            if start > self.now or (end is not None and end <= self.now and pid not in self.linger):
                continue
            rows.append((pid, p.get("ppid", 0), 1000.0 + start, p.get("cpu", 0.0), p.get("image", "a.exe")))
        return rows

    def open(self, pid):
        if not self.procs[pid].get("openable", True):
            return None
        self.opened.append(pid)
        return pid

    def times(self, handle):
        p = self.procs[handle]
        end = p.get("end")
        exited = 1000.0 + end if end is not None and end <= self.now else 0.0
        return (p.get("reused_create", 1000.0 + p.get("start", -1.0)), exited, p.get("final", p.get("cpu", 0.0)))

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def readers(self, **over):
        it = iter(self.sys)
        readers = {
            "table": self.table,
            "open": self.open,
            "times": self.times,
            "cmdline": lambda h: self.procs[h].get("cmd"),
            "close": self.closed.append,
            "system_times": lambda: next(it),
            "sessions": dict,
            "cores": lambda: 4,
            "clock": lambda: self.now,
            "thread_clock": lambda: self.cpu,
            "sleep": self.sleep,
        }
        readers.update(over)
        return readers


def _run(box, seen=None, **over):
    return proc_storm.sample(1.0, 0.1, 0.4, readers=box.readers(**over), seen=seen)


def test_process_that_starts_and_ends_is_short_lived_and_one_alive_is_not():
    box = Box({
        10: {"start": 0.15, "end": 0.45, "cpu": 0.1, "final": 0.4},
        11: {"start": 0.25, "cpu": 0.1, "final": 0.2},
        12: {"cpu": 5.0},
    })
    seen: list = []
    out = _run(box, seen)
    assert out["starts"] == 2
    assert seen == [(10, 1000.15), (11, 1000.25)]
    assert out["starts_per_s"] == pytest.approx(2 / out["window_s"], abs=0.1)
    capacity = 4 * out["window_s"]
    assert out["short_lived_pct"] == pytest.approx(100 * 0.4 / capacity, abs=0.1)
    assert out["kernel_pct"] == pytest.approx(100 * 1 / capacity, abs=0.1)
    assert out["unattributed_pct"] == pytest.approx(100 * (4 - 0.6) / capacity, abs=0.1)
    assert sorted(box.closed) == sorted(box.opened) == [10, 11]
    assert set(out) == {
        "window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "kernel_pct",
        "unattributed_pct", "probe_cpu_s", "kinds"}


def test_baseline_process_is_charged_its_delta_only():
    box = Box({12: {"cpu": 5.0}})
    real = box.table

    def table():
        if box.now >= 0.5:
            box.procs[12]["cpu"] = 6.0
        return real()

    out = _run(box, table=table)
    assert out["unattributed_pct"] == pytest.approx(100 * 3 / (4 * out["window_s"]), abs=0.1)
    assert out["starts"] == 0 and out["kinds"] == []


def test_unopenable_process_counts_and_ends_when_absent_from_the_final_table():
    box = Box({
        10: {"start": 0.15, "end": 0.45, "cpu": 0.4, "openable": False},
        11: {"start": 0.15, "cpu": 0.2, "openable": False},
    })
    out = _run(box)
    assert out["starts"] == 2
    assert out["short_lived_pct"] == pytest.approx(100 * 0.4 / (4 * out["window_s"]), abs=0.1)
    assert box.closed == []


def test_pid_reuse_is_two_processes_and_a_reused_open_is_not_trusted():
    box = Box({10: {"cpu": 1.0}})

    def table():
        start = -1.0 if box.now < 0.5 else 0.5
        return [(10, 0, 1000.0 + start, 0.3, "a.exe")]

    box.procs[10]["reused_create"] = 1.0
    seen: list = []
    out = _run(box, seen, table=table)
    assert out["starts"] == 1 and seen == [(10, 1000.5)]
    assert box.closed == box.opened == [10]


def test_pid_0_idle_time_is_not_observed_cpu():
    box = Box({0: {"cpu": 100.0}})
    real = box.table

    def table():
        box.procs[0]["cpu"] += 1.0
        return real()

    out = _run(box, table=table)
    assert out["unattributed_pct"] == pytest.approx(100 * 4 / (4 * out["window_s"]), abs=0.1)
    assert box.opened == [] and out["starts"] == 0


def test_dead_intermediate_parent_still_attributes_and_a_later_born_parent_does_not(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    box = Box({
        5: {"cpu": 1.0},
        6: {"start": 0.15, "end": 0.35, "ppid": 5, "image": "cmd.exe"},
        7: {"start": 0.45, "ppid": 6, "image": "b.exe"},
        8: {"start": 0.55, "ppid": 9, "image": "c.exe"},
        9: {"start": 0.65, "ppid": 5, "image": "d.exe"},
    })
    sessions = {5: {"sessionId": "abcdef0123456789", "cwd": str(tmp_path / "repo")}}
    out = _run(box, sessions=lambda: sessions)
    by_kind = {k["kind"]: (k["session"], k["repo"]) for k in out["kinds"]}
    assert by_kind["b.exe"] == ("abcdef01", "repo")
    assert by_kind["c.exe"] == ("?", "?")


def test_held_handle_entry_still_listed_after_exit_is_ended():
    box = Box({10: {"start": 0.15, "end": 0.35, "cpu": 0.4}}, linger=[10])
    out = _run(box)
    assert out["short_lived_pct"] > 0


def test_kinds_group_cap_and_never_carry_the_command_line():
    procs = {
        100 + i: {"start": 0.15, "cpu": 0.01, "image": "git.exe",
                  "cmd": '"C:\\Program Files\\Git\\git.exe" -C C:\\x -c a=b status --secret=hunter2'}
        for i in range(3)
    }
    procs[200] = {"start": 0.15, "cpu": 0.5, "image": "python.exe", "cmd": "python -u C:\\a\\tool.py --token t"}
    for i in range(6):
        procs[300 + i] = {"start": 0.15, "image": f"k{i}.exe"}
    out = _run(Box(procs))
    kinds = out["kinds"]
    assert len(kinds) == 5
    assert kinds[0]["kind"] == "python.exe tool.py"
    assert (kinds[1]["kind"], kinds[1]["count"]) == ("git.exe status", 3)
    assert "hunter2" not in str(out) and "token" not in str(out)


@pytest.mark.parametrize("image,cmd", [
    ("cmd.exe", 'cmd /c "set TOKEN=hunter2 && run.cmd"'),
    ("bash.exe", 'bash -c "TOKEN=hunter2 x.sh"'),
])
def test_a_quoted_command_string_ending_in_a_script_name_is_not_a_kind(image, cmd):
    out = _run(Box({10: {"start": 0.15, "image": image, "cmd": cmd}}))
    assert out["kinds"][0]["kind"] == image


def test_budget_stretches_the_sleep_and_stops_polling_when_spent():
    cheap = Box({})
    _run(cheap)
    ahead = Box({}, poll_cost=0.1)
    out = _run(ahead)
    assert max(ahead.sleeps) > max(cheap.sleeps)
    assert out["polls"] < 10
    spent = Box({}, poll_cost=0.45)
    out = _run(spent)
    assert spent.sleeps == [] and out["polls"] == 1 and out["window_s"] < 1.0


@pytest.mark.parametrize("failing", ["table", "system_times", "cmdline", "sessions", "times"])
def test_reader_failure_returns_none_and_closes_every_handle(failing):
    box = Box({10: {"start": 0.15, "cpu": 0.1}, 11: {"start": 0.45}})
    real = box.readers()[failing]
    calls = {"n": 0}

    def boom(*args):
        calls["n"] += 1
        if calls["n"] > {"table": 4, "system_times": 1, "times": 1}.get(failing, 0):
            raise OSError("boom")
        return real(*args)

    assert _run(box, **{failing: boom}) is None
    assert sorted(box.closed) == sorted(box.opened)


def test_none_off_windows(monkeypatch):
    monkeypatch.setattr(proc_storm, "_IS_WINDOWS", False)
    assert proc_storm.sample() is None


def test_imports_neither_subprocess_nor_psutil():
    tree = ast.parse(Path(proc_storm.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
    assert not names & {"subprocess", "psutil"}


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_live_half_second_window_returns_the_full_shape():
    seen: list = []
    out = proc_storm.sample(0.5, seen=seen)
    assert out is not None
    assert set(out) == {
        "window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "kernel_pct",
        "unattributed_pct", "probe_cpu_s", "kinds"}
    assert out["polls"] >= 1 and out["probe_cpu_s"] < 0.5
    assert len(seen) == out["starts"]
