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
    assert out["short_lived_starts"] == 1
    assert out["busy_pct"] == pytest.approx(100 * 4 / capacity, abs=0.1)
    assert set(out) == {
        "window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "short_lived_starts",
        "busy_pct", "kernel_pct", "unattributed_pct", "probe_cpu_s", "kinds"}


@pytest.mark.parametrize("openable", [True, False])
def test_short_lived_is_bounded_by_short_s_not_by_the_window(openable):
    box = Box({
        10: {"start": 0.5, "end": 1.0, "cpu": 0.1, "openable": openable},
        11: {"start": 0.5, "end": 5.0, "cpu": 0.1, "openable": openable},
    })
    out = proc_storm.sample(8.0, 0.1, 0.4, readers=box.readers())
    assert out["starts"] == 2 and out["short_lived_starts"] == 1
    assert proc_storm.sample(8.0, 0.1, 0.4, readers=Box(box.procs).readers(), short_s=6.0)["short_lived_starts"] == 2


def test_kinds_max_none_returns_every_group():
    procs = {300 + i: {"start": 0.15, "image": f"k{i}.exe"} for i in range(8)}
    assert len(proc_storm.sample(1.0, 0.1, 0.4, readers=Box(procs).readers(), kinds_max=None)["kinds"]) == 8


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


def _chains(procs, **over):
    box = Box(procs)
    out = proc_storm.sample(
        1.0, 0.1, 0.4, readers=box.readers(**over), chains=lambda kind: kind.startswith("leaf"))
    assert sorted(box.closed) == sorted(box.opened)
    return out["chains"]


def test_chains_names_ancestors_nearest_first_and_groups_by_kind_and_chain():
    procs = {
        1: {"image": "claude.exe"},
        2: {"ppid": 1, "image": "bash.exe", "cmd": "bash.exe C:\\x\\loop.sh"},
        3: {"start": 0.15, "end": 0.35, "ppid": 2, "image": "leaf.exe"},
        4: {"start": 0.45, "ppid": 2, "image": "leaf.exe"},
        5: {"start": 0.45, "ppid": 2, "image": "other.exe"},
    }
    assert _chains(procs) == [{"kind": "leaf.exe", "chain": ["bash.exe loop.sh", "claude.exe"], "count": 2}]


def test_chains_resolves_a_parent_born_in_the_same_poll_and_listed_after_its_child():
    procs = {
        3: {"start": 0.15, "ppid": 4, "image": "leaf.exe"},
        4: {"start": 0.15, "image": "python.exe", "cmd": "python.exe -m pkg.mod"},
    }
    assert _chains(procs)[0]["chain"] == ["python.exe -m pkg.mod"]


def test_chains_end_at_a_parent_that_was_never_seen():
    procs = {3: {"start": 0.15, "ppid": 77, "image": "leaf.exe"}}
    assert _chains(procs)[0]["chain"] == ["(exited)"]


def test_chains_end_at_a_reused_pid():
    procs = {
        3: {"start": 0.15, "ppid": 4, "image": "leaf.exe"},
        4: {"start": 0.16, "image": "stranger.exe"},
    }
    assert _chains(procs)[0]["chain"] == ["(exited)"]


def test_chains_keep_the_name_of_a_parent_that_exits_after_the_first_sight():
    procs = {
        2: {"end": 0.5, "image": "bash.exe"},
        3: {"start": 0.65, "ppid": 2, "image": "leaf.exe"},
    }
    assert _chains(procs)[0]["chain"] == ["bash.exe"]


def test_chains_name_an_unopenable_ancestor_by_image():
    procs = {
        2: {"image": "svc.exe", "openable": False},
        3: {"start": 0.15, "ppid": 2, "image": "leaf.exe"},
    }
    assert _chains(procs)[0]["chain"] == ["svc.exe"]


def test_chains_stop_at_six_ancestors():
    procs = {i: {"ppid": i - 1, "image": f"p{i}.exe"} for i in range(1, 10)}
    procs[20] = {"start": 0.15, "ppid": 9, "image": "leaf.exe"}
    assert _chains(procs)[0]["chain"] == [f"p{i}.exe" for i in range(9, 3, -1)]


@pytest.mark.parametrize("image,cmd,label", [
    ("python.exe", "python.exe -u -X utf8 -m pytest C:\\s\\test_a.py", "python.exe -m pytest"),
    ("python.exe", "python.exe C:\\s\\tool.py -m hunter2", "python.exe tool.py"),
    ("python.exe", "python.exe -m C:\\s\\hunter2", "python.exe"),
    ("python.exe", "python.exe -c pass -m hunter2", "python.exe"),
    ("git.exe", "git.exe commit -m hunter2", "git.exe commit"),
])
def test_chains_label_a_module_run_and_carry_no_path_or_command_line(image, cmd, label):
    procs = {
        2: {"image": image, "cmd": cmd},
        3: {"start": 0.15, "ppid": 2, "image": "leaf.exe"},
    }
    out = _chains(procs)
    assert out[0]["chain"] == [label]
    assert "hunter2" not in str(out) and "\\" not in str(out)


def test_default_call_has_no_chains_and_opens_no_ancestor():
    box = Box({2: {"image": "bash.exe"}, 3: {"start": 0.15, "ppid": 2, "image": "leaf.exe"}})
    assert "chains" not in _run(box)
    assert box.opened == [3]


def test_imports_neither_subprocess_nor_psutil():
    tree = ast.parse(Path(proc_storm.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
    assert not names & {"subprocess", "psutil"}


_SERVICE_PIDS = {"InventorySvc": (20, 1), "Winmgmt": (30, 1), "Stopped": (0, 0)}


def _service_box(**extra):
    procs = {
        4: {"image": "System", "cpu": 10.0},
        10: {"image": "MsMpEng.exe", "cpu": 5.0},
        20: {"image": "svchost.exe", "cpu": 2.0},
        30: {"image": "svchost.exe", "cpu": 3.0},
        31: {"image": "WmiPrvSE.exe", "cpu": 1.0},
        40: {"image": "CSRSS.EXE", "cpu": 0.5},
        41: {"image": "csrss.exe", "cpu": 0.5},
    }
    procs.update(extra.get("procs", {}))
    return Box(procs)


def _services(box, listings=(_SERVICE_PIDS, _SERVICE_PIDS), **over):
    """Rows of one sample; `listings` are the service lists at the two ends, an exception is raised."""
    it = iter(listings)

    def service_pids():
        listing = next(it)
        if isinstance(listing, Exception):
            raise listing
        return listing

    out = proc_storm.sample(1.0, 0.1, 0.4, readers=box.readers(service_pids=service_pids, **over), services=True)
    assert sorted(box.closed) == sorted(box.opened)
    return out["services"]


def _busy(box, deltas):
    """A `table` reader that adds each pid's delta to its CPU once the window is half over."""
    real, done = box.table, set()

    def table():
        if box.now >= 0.5:
            for pid, delta in deltas.items():
                if pid not in done:
                    box.procs[pid]["cpu"] += delta
                    done.add(pid)
        return real()

    return table


def test_services_charge_each_row_its_cpu_in_the_window():
    box = _service_box()
    rows = _services(box, table=_busy(box, {4: 0.4, 10: 0.1, 20: 0.2, 30: 0.3, 31: 0.05, 40: 0.01, 41: 0.02}))
    assert rows == {
        "Defender": {"cpu_s": 0.1}, "InventorySvc": {"cpu_s": 0.2}, "WMI": {"cpu_s": 0.35},
        "System": {"cpu_s": 0.4}, "csrss": {"cpu_s": 0.03}}


def test_an_idle_service_process_is_a_true_zero():
    assert set(row["cpu_s"] for row in _services(_service_box()).values()) == {0.0}


def test_a_wmiprvse_born_and_ended_in_the_window_is_charged_its_final_cpu():
    box = _service_box(procs={32: {"start": 0.15, "end": 0.35, "image": "wmiprvse.exe", "cpu": 0.1, "final": 0.7}})
    assert _services(box)["WMI"] == {"cpu_s": 0.7}


def test_no_wmiprvse_still_measures_wmi():
    box = _service_box()
    del box.procs[31]
    assert _services(box)["WMI"] == {"cpu_s": 0.0}


@pytest.mark.parametrize("listings,reason", [
    (({"Winmgmt": (30, 2), "InventorySvc": (20, 1)},) * 2, "its process also hosts other services"),
    ((_SERVICE_PIDS, {"Winmgmt": (30, 2)}), "its process also hosts other services"),
    (({"Winmgmt": (0, 0)},) * 2, "the service is not running"),
    (({},) * 2, "the service is not running"),
    ((_SERVICE_PIDS, {"Winmgmt": (33, 1)}), "its pid changed during the window"),
    ((_SERVICE_PIDS, {"Winmgmt": (0, 0)}), "its pid changed during the window"),
    ((OSError("denied"), _SERVICE_PIDS), "the service list could not be read"),
    ((_SERVICE_PIDS, OSError("denied")), "the service list could not be read"),
])
def test_an_unreadable_service_half_leaves_wmi_unmeasured(listings, reason):
    rows = _services(_service_box(), listings)
    assert rows["WMI"] == {"unmeasured": reason}
    assert rows["System"] == {"cpu_s": 0.0} and rows["Defender"] == {"cpu_s": 0.0}


def test_a_service_list_failure_keeps_the_rest_of_the_sample():
    def boom():
        raise OSError("denied")

    out = proc_storm.sample(
        1.0, 0.1, 0.4, readers=_service_box().readers(service_pids=boom), services=True)
    assert out["polls"] >= 1 and out["busy_pct"] > 0
    assert out["services"]["InventorySvc"] == {"unmeasured": "the service list could not be read"}


@pytest.mark.parametrize("pid,name", [
    (10, "Defender"), (20, "InventorySvc"), (30, "WMI"), (4, "System")])
def test_a_missing_process_is_unmeasured_not_zero(pid, name):
    box = _service_box()
    del box.procs[pid]
    assert _services(box)[name] == {"unmeasured": "no process with that image was seen"}


def test_no_csrss_is_unmeasured():
    box = _service_box()
    del box.procs[40], box.procs[41]
    assert _services(box)["csrss"] == {"unmeasured": "no process with that image was seen"}


def test_default_call_has_no_services_and_reads_no_service_list():
    def boom():
        raise AssertionError("read")

    assert "services" not in _run(_service_box(), service_pids=boom)


def test_parse_table_follows_a_changed_cpu_time_and_keeps_the_row_shape():
    names: dict = {}

    def parse(user):
        image = "a.exe".encode("utf-16-le")
        buf = bytearray(proc_storm._SPI.size + len(image))
        proc_storm._SPI.pack_into(
            buf, 0, 0, proc_storm._FILETIME_EPOCH_OFFSET + 5 * _S, user, _S, len(image), len(image),
            1000 + proc_storm._SPI.size, 7, 3)
        buf[proc_storm._SPI.size:] = image
        return proc_storm._parse_table(buf, 1000, names)

    assert parse(_S) == [(7, 3, 5.0, 2.0, "a.exe")]
    assert parse(_S) == [(7, 3, 5.0, 2.0, "a.exe")]
    assert parse(3 * _S) == [(7, 3, 5.0, 4.0, "a.exe")]


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_live_service_list_names_the_two_services_with_their_hosts():
    listing = proc_storm._windows_readers()["service_pids"]()
    by_name = {name.lower(): held for name, held in listing.items()}
    for name in ("winmgmt", "inventorysvc"):
        pid, hosted = by_name[name]
        assert (hosted >= 1) if pid else (hosted == 0)


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_live_half_second_window_returns_the_full_shape():
    seen: list = []
    out = proc_storm.sample(0.5, seen=seen)
    assert out is not None
    assert set(out) == {
        "window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "short_lived_starts",
        "busy_pct", "kernel_pct", "unattributed_pct", "probe_cpu_s", "kinds"}
    assert out["polls"] >= 1 and out["probe_cpu_s"] < 0.5
    assert len(seen) == out["starts"]


@pytest.mark.parametrize("image,cmd", [
    ("unimatrix-send.exe", 'unimatrix-send.exe peer "hunter2.py"'),
    ("node.exe", "node.exe --out=clientname.js"),
    ("grep.exe", "grep.exe --include=acme-secret.py"),
    ("bash.exe", "bash.exe -c echo${IFS}hunter2>x.sh"),
    ("bash.exe", "bash.exe -lc echo${IFS}hunter2>x.sh"),
    ("python.exe", "python.exe -Ic open('hunter2.py')"),
    ("pwsh.exe", "pwsh.exe -Comm hunter2>x.ps1"),
    ("pwsh.exe", "pwsh.exe -cwa hunter2.ps1"),
    ("powershell.exe", "powershell.exe type>hunter2.ps1"),
    ("cmd.exe", "cmd.exe /c echo>hunter2.cmd"),
    ("python.exe", "python.exe - hunter2.py"),
    ("python.exe", "python.exe - -m hunter2"),
    ("python.exe", "python.exe -cpass -m hunter2.py"),
    ("node.exe", "node.exe - hunter2.js"),
    ("node.exe", "node.exe --experimental-loader hunter2.mjs"),
])
def test_an_argument_outside_the_script_position_is_never_published(image, cmd):
    assert proc_storm._kind(image, cmd) == image
    assert proc_storm._label(image, cmd) == image


@pytest.mark.parametrize("image,cmd,kind", [
    ("python.exe", "python.exe a.py private.sh", "python.exe a.py"),
    ("python.exe", "python.exe -X utf8 x.py", "python.exe x.py"),
    ("bash.exe", "bash.exe x.sh", "bash.exe x.sh"),
    ("pwsh.exe", "pwsh.exe -NoProfile -ExecutionPolicy Bypass -File x.ps1", "pwsh.exe x.ps1"),
    ("cmd.exe", "cmd.exe /d /c x.cmd", "cmd.exe x.cmd"),
    ("hook-run.exe", "hook-run.exe hook-dispatch.py", "hook-run.exe hook-dispatch.py"),
])
def test_a_launcher_keeps_its_script_name(image, cmd, kind):
    assert proc_storm._kind(image, cmd) == kind
