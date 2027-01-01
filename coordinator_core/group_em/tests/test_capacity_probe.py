"""capacity_probe.sample: FIELDS contract, per-OS commit memory, never-raises, spawn count, real host."""

import json
import os
import subprocess
import time

import pytest

from coordinator_core.group_em import capacity_probe, fleet_live

LINUX_MEMINFO = """MemTotal:       16384000 kB
MemAvailable:    8192000 kB
SwapTotal:       4096000 kB
SwapFree:        3072000 kB
CommitLimit:    12288000 kB
Committed_AS:    9216000 kB
"""

READERS = {
    "box": lambda: "box-1",
    "alias": lambda: "gipsy",
    "os": lambda: "Linux",
    "cores": lambda: 24,
    "cpu_model": lambda: "Test CPU",
    "memory": lambda: (98304, 40000, 120000, 70000),
    "cpu_pct": lambda: 12.5,
    "load5": lambda: 1.5,
    "gpus": lambda: [
        {"index": 0, "name": "G1", "vram_total_mib": 24000, "vram_used_mib": 100, "util_pct": 3},
        {"index": 1, "name": "G2", "vram_total_mib": 24000, "vram_used_mib": 50, "util_pct": 9},
    ],
    "disks": lambda: [{"mount": "/data", "total_gb": 1.0, "free_gb": 0.5, "floor_gb": 50.0}],
    "sessions": lambda: 7,
    "jobs": lambda: [{"run": "r1", "job_type": "t", "gpu_index": 0}],
    "gpu_slot_holder": lambda: "s1",
    "editor_slot_holder": lambda: None,
    "top_cpu": lambda: [{"pid": 1, "comm": "a", "pcpu": 9.0}],
    "top_ram": lambda: [{"pid": 2, "comm": "b", "rss_mb": 5}],
}


def test_sample_keys_equal_fleet_live_fields_and_fill_from_readers():
    row = capacity_probe.sample(now=100.0, readers=READERS)
    assert tuple(row) == tuple(fleet_live.FIELDS)
    assert row["state"] == "ok" and row["maxima_source"] == "live"
    assert (row["box"], row["alias"], row["os"]) == ("box-1", "gipsy", "Linux")
    assert (row["ram_total_mb"], row["ram_free_mb"]) == (98304, 40000)
    assert (row["commit_limit_mb"], row["commit_used_mb"]) == (120000, 70000)
    assert row["vram_used_mib"] == 150 and row["gpu_util_pct"] == 9
    assert row["sampled_at"] == 100.0 and row["last_seen"] == 100.0
    assert row["jobs"][0]["run"] == "r1"
    assert row["gpu_slot_holder"] == "s1" and row["editor_slot_holder"] is None
    assert row["top_ram"][0]["rss_mb"] == 5


def test_sample_carries_the_stamped_verdicts_the_fleet_row_has_keys_for(monkeypatch):
    # The verdict keys ride the row only once fleet_live.FIELDS names them; the row is never widened here.
    monkeypatch.setattr(fleet_live, "FIELDS", fleet_live.FIELDS + ("saturated", "mem_critical", "paused"))
    verdicts = {"saturated": True, "mem_critical": True, "paused": 2, "top_cpu": [{"pid": 9}]}
    row = capacity_probe.sample(now=1.0, readers={**READERS, "verdicts": lambda: verdicts})
    assert (row["saturated"], row["mem_critical"], row["paused"]) == (True, True, 2)
    assert row["top_cpu"] == [{"pid": 1, "comm": "a", "pcpu": 9.0}]  # the live ps list, not the stamped one


def test_sample_without_verdict_keys_in_fields_leaves_the_row_unchanged():
    row = capacity_probe.sample(now=1.0, readers={**READERS, "verdicts": lambda: {"saturated": True}})
    assert "saturated" not in row and tuple(row) == tuple(fleet_live.FIELDS)


def test_sample_never_raises_when_every_reader_fails():
    def boom():
        raise RuntimeError("x")

    row = capacity_probe.sample(readers={k: boom for k in capacity_probe._DEFAULT_READERS})
    assert tuple(row) == tuple(fleet_live.FIELDS)
    assert row["ram_total_mb"] is None and row["gpus"] == [] and row["top_cpu"] == [] and row["jobs"] == []
    assert row["vram_used_mib"] is None and row["gpu_util_pct"] is None


def test_malformed_readers_degrade_to_none_or_empty():
    row = capacity_probe.sample(readers={**READERS, "memory": lambda: "bad", "gpus": lambda: "x",
                                         "top_cpu": lambda: None})
    assert row["commit_used_mb"] is None and row["gpus"] == [] and row["top_cpu"] == []


def test_windows_commit_charge_and_limit_from_pagefile_totals():
    row_mem = capacity_probe.read_memory(
        system="Windows", ram=(1000, 4000), windows_pagefile=lambda: (200000, 150000))
    assert row_mem == (4000, 1000, 200000, 50000)


def test_linux_commit_uses_commitlimit_and_committed_as():
    assert capacity_probe.read_memory(system="Linux", meminfo_text=LINUX_MEMINFO, ram=(8000, 16000)) == (
        16000, 8000, 12000, 9000)


def test_linux_commit_falls_back_to_ram_plus_swap_without_commit_keys():
    text = "".join(line + "\n" for line in LINUX_MEMINFO.splitlines() if not line.startswith("Commit"))
    _total, _free, limit, used = capacity_probe.read_memory(system="Linux", meminfo_text=text, ram=(8000, 16000))
    assert limit == 16000 + 4000
    assert used == (16000 - 8000) + (4000 - 3000)


def test_darwin_commit_is_ram_plus_swap():
    got = capacity_probe.read_memory(system="Darwin", ram=(5000, 16000), darwin_swap=lambda: (2048, 512))
    assert got == (16000, 5000, 16000 + 2048, (16000 - 5000) + 512)


def test_darwin_without_swap_reading_leaves_commit_none():
    got = capacity_probe.read_memory(system="Darwin", ram=(5000, 16000), darwin_swap=lambda: None)
    assert got[2:] == (None, None)


def test_read_memory_never_raises_on_reader_failure():
    def boom():
        raise OSError("x")

    assert capacity_probe.read_memory(system="Windows", ram=(1, 2), windows_pagefile=boom) == (2, 1, None, None)


def test_disk_floor_env_overrides_named_default(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISK_FLOOR_GB", raising=False)
    assert capacity_probe.disk_floor_gb() == capacity_probe.DEFAULT_DISK_FLOOR_GB
    monkeypatch.setenv("COORDINATOR_DISK_FLOOR_GB", "12.5")
    assert capacity_probe.disk_floor_gb() == 12.5
    monkeypatch.setenv("COORDINATOR_DISK_FLOOR_GB", "junk")
    assert capacity_probe.disk_floor_gb() == capacity_probe.DEFAULT_DISK_FLOOR_GB


def test_read_disks_carries_floor_and_skips_unreadable(tmp_path):
    rows = capacity_probe.read_disks(mounts=[str(tmp_path), str(tmp_path / "missing")], floor=7.0)
    assert [r["mount"] for r in rows] == [str(tmp_path)]
    assert rows[0]["floor_gb"] == 7.0 and rows[0]["total_gb"] > 0


def test_slot_holder_reads_record_under_settings_home(monkeypatch, tmp_path):
    box = tmp_path / "state" / "group-em" / "box"
    box.mkdir(parents=True)
    (box / "gpu-slot.json").write_text(json.dumps({"session_id": "abc"}), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert capacity_probe._slot_holder("gpu", []) == "abc"
    assert capacity_probe._slot_holder("editor", []) is None


def test_gpu_slot_holder_falls_back_to_grant_pinning_a_gpu(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    jobs = [{"run": "cpu-run", "gpu_index": None}, {"run": "gpu-run", "gpu_index": 1}]
    assert capacity_probe._slot_holder("gpu", jobs) == "gpu-run"
    assert capacity_probe._slot_holder("editor", jobs) is None


def test_jobs_are_the_live_admission_grants(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    ledger = tmp_path / "state" / "group-em" / "box" / "capacity-grants.jsonl"
    ledger.parent.mkdir(parents=True)
    now = time.time()
    rows = [{"run": "live", "job_type": "t", "granted_at": now, "ttl_s": 600, "ram_mb": 10},
            {"run": "old", "job_type": "t", "granted_at": now - 99999, "ttl_s": 600}]
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert [j["run"] for j in capacity_probe.read_jobs()] == ["live"]


def test_real_host_sample_fills_maxima_commit_and_spawns_at_most_one_child(monkeypatch):
    spawns = []
    real_popen = subprocess.Popen

    class CountingPopen(real_popen):
        def __init__(self, *a, **k):
            spawns.append(a[0] if a else k.get("args"))
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    started = time.process_time()
    row = capacity_probe.sample()
    cost = time.process_time() - started
    assert tuple(row) == tuple(fleet_live.FIELDS)
    assert row["state"] == "ok" and row["os"] and row["cores"] >= 1
    assert row["ram_total_mb"] > 0 and row["disks"]
    assert row["commit_limit_mb"] and row["commit_used_mb"] is not None
    assert row["sampled_at"] and row["top_ram"]
    # subprocess.run spawns through the patched Popen, so one counter sees every child.
    # top_cpu and top_ram share one ps on macOS; Linux reads /proc and Windows its own API.
    assert len(spawns) == (1 if row["os"] == "Darwin" else 0), spawns
    assert cost < 0.5, cost
    json.dumps(row)


def test_posix_ps_parses_ppid_and_comm_with_spaces(monkeypatch):
    class Done:
        returncode = 0
        stdout = (b"  10     1  2048  12.5 02-03:04:05 /Applications/My App/bin\n"
                  b"  11    10  1024   3.0    00:18 node\n"
                  b"  12    10  1024   3.0   bogus node\n")

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a[0]) or Done())
    rows = capacity_probe._posix_ps()
    assert rows[0] == {"pid": 10, "ppid": 1, "comm": "/Applications/My App/bin", "pcpu": 12.5, "rss_mb": 2,
                       "age_s": 2 * 86400 + 3 * 3600 + 4 * 60 + 5}
    assert rows[1]["ppid"] == 10 and rows[1]["age_s"] == 18
    assert [r["pid"] for r in rows] == [10, 11, 12]
    assert "age_s" not in rows[2] and rows[2]["rss_mb"] == 1
    assert len(calls) == 1 and "etime=" in calls[0][-1] and calls[0][-1].endswith("comm=")


@pytest.mark.skipif(capacity_probe.gpu_sample.host_system() != "Linux", reason="reads /proc, which only Linux has")
def test_linux_rows_come_from_proc_with_the_fields_of_ps(monkeypatch):
    table = {r["pid"]: r for r in capacity_probe._posix_ps()}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("started a process"))
    rows = {r["pid"]: r for r in capacity_probe._posix_rows()}
    mine, theirs = rows[os.getpid()], table[os.getpid()]
    assert set(mine) == set(theirs) and mine["ppid"] == theirs["ppid"] == os.getppid()
    assert mine["comm"] == theirs["comm"]
    assert abs(mine["age_s"] - theirs["age_s"]) <= 2
    assert abs(mine["rss_mb"] - theirs["rss_mb"]) <= 16


def test_only_linux_reads_proc(monkeypatch):
    monkeypatch.setattr(capacity_probe, "_posix_ps", lambda: ["ps"])
    monkeypatch.setattr(capacity_probe, "_linux_proc_rows", lambda: ["proc"])
    for system, expected in (("Darwin", ["ps"]), ("Linux", ["proc"])):
        monkeypatch.setattr(capacity_probe.gpu_sample, "host_system", lambda system=system: system)
        assert capacity_probe._posix_rows() == expected


@pytest.mark.parametrize("text,seconds", [("00:18", 18), ("53:40", 3220), ("01:53:40", 6820),
                                          ("1-00:00:01", 86401), ("x", None), ("1:2:3:4", None), ("", None)])
def test_parse_etime(text, seconds):
    assert capacity_probe.parse_etime(text) == seconds


def _ps(pid, ppid, comm, pcpu, age):
    return {"pid": pid, "ppid": ppid, "comm": comm, "pcpu": pcpu, "rss_mb": 1, "age_s": age}


def test_hot_worker_under_a_53m_job_carries_the_jobs_age(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    rows = [_ps(300, 1, "python", 0.0, 3220), _ps(400, 300, "python", 128.0, 18)]
    top = capacity_probe._posix_top_cpu(rows)
    assert top[0]["pid"] == 400 and top[0]["age_s"] == 18 and top[0]["tree_age_s"] == 3220
    assert top[0]["session"] == "?"


def test_fresh_hot_process_from_an_old_shell_does_not_inherit_the_shells_age(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    rows = [_ps(100, 1, "login", 0.0, 900000), _ps(200, 100, "-zsh", 0.0, 800000),
            _ps(300, 200, "python", 90.0, 5)]
    top = capacity_probe._posix_top_cpu(rows)
    assert top[0]["tree_age_s"] == 5


def test_tree_age_stops_at_a_session_process_and_the_sampler_and_a_missing_age_row(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions",
                        lambda: {200: {"sessionId": "abcdef123456", "cwd": ""}})
    rows = [_ps(200, 1, "claude", 0.0, 99999), _ps(300, 200, "python", 0.0, 3000),
            _ps(400, 300, "python", 70.0, 10)]
    assert capacity_probe._posix_top_cpu(rows)[0]["tree_age_s"] == 3000
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    monkeypatch.setattr(capacity_probe.os, "getpid", lambda: 300)
    assert capacity_probe._posix_top_cpu(rows)[0]["tree_age_s"] == 10
    monkeypatch.setattr(capacity_probe.os, "getpid", lambda: 12345)
    gap = [_ps(400, 300, "python", 70.0, 10)]
    assert capacity_probe._posix_top_cpu(gap)[0]["tree_age_s"] == 10


def test_a_cold_old_unattributed_parent_outside_the_top_n_is_appended(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions",
                        lambda: {200: {"sessionId": "abcdef123456", "cwd": ""}})
    hot = [_ps(500 + i, 1, "busy", 90.0 - i, 5) for i in range(capacity_probe.TOP_N)]
    cold = _ps(300, 1, "python", 0.4, 3220)
    young = _ps(301, 1, "python", 0.3, 100)
    idle = _ps(302, 1, "python", 0.0, 9000)
    session_owned = [_ps(200, 1, "claude", 0.2, 99999), _ps(201, 200, "node", 0.2, 5000)]
    top = capacity_probe._posix_top_cpu(hot + [cold, young, idle] + session_owned)
    pids = [e["pid"] for e in top]
    assert pids[:capacity_probe.TOP_N] == [r["pid"] for r in hot]
    assert pids[capacity_probe.TOP_N:] == [300]
    assert top[-1]["session"] == "?" and top[-1]["tree_age_s"] == 3220


def test_a_zero_pcpu_daemon_outside_the_top_n_is_not_appended(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    hot = [_ps(500 + i, 1, "busy", 90.0 - i, 5) for i in range(capacity_probe.TOP_N)]
    daemon = _ps(77, 1, "mdworker", 0.0, 400000)
    top = capacity_probe._posix_top_cpu(hot + [daemon])
    assert [e["pid"] for e in top] == [r["pid"] for r in hot]


def test_long_lived_system_daemon_outside_the_top_n_is_not_appended(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    hot = [_ps(500 + i, 1, "busy", 90.0 - i, 5) for i in range(capacity_probe.TOP_N)]
    daemon = _ps(77, 1, "/usr/libexec/syslogd", 0.6, 400000)
    top = capacity_probe._posix_top_cpu(hot + [daemon])
    assert [e["pid"] for e in top] == [r["pid"] for r in hot]


def test_long_lived_extras_are_capped(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    hot = [_ps(500 + i, 1, "busy", 90.0, 5) for i in range(capacity_probe.TOP_N)]
    cold = [_ps(300 + i, 1, "python", 0.5, 3000) for i in range(6)]
    top = capacity_probe._posix_top_cpu(hot + cold)
    assert len(top) == capacity_probe.TOP_N + capacity_probe.LONG_LIVED_EXTRA


def test_long_lived_scan_stops_at_the_scan_cap(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    hot = [_ps(500 + i, 1, "busy", 90.0, 5) for i in range(capacity_probe.TOP_N)]
    young = [_ps(1000 + i, 1, "python", 5.0 - i * 0.001, 10) for i in range(capacity_probe._LONG_LIVED_SCAN)]
    beyond = _ps(300, 1, "python", 0.2, 9000)
    top = capacity_probe._posix_top_cpu(hot + young + [beyond])
    assert 300 not in [e["pid"] for e in top]
    within = _ps(301, 1, "python", 6.0, 9000)
    top = capacity_probe._posix_top_cpu(hot + young + [within])
    assert 301 in [e["pid"] for e in top]


def test_rows_without_age_leave_tree_age_absent(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    top = capacity_probe._posix_top_cpu([{"pid": 5, "ppid": 1, "comm": "x", "pcpu": 9.0, "rss_mb": 1}])
    assert "age_s" not in top[0] and "tree_age_s" not in top[0]


def test_windows_rows_carry_age_from_the_creation_filetime_in_seconds(monkeypatch):
    now = 1_800_000_000.0
    created = int((now - 3220 + capacity_probe._FILETIME_UNIX_EPOCH_S) * capacity_probe._FILETIME_PER_S)
    rows = [{"pid": 7, "ppid": 3, "pcpu": 40.0, "comm": "w.exe"}, {"pid": 8, "ppid": 3, "pcpu": 1.0, "comm": "n.exe"}]
    out = capacity_probe._with_windows_age(rows, {"cpu": {7: (created, 1.0)}}, now)
    assert out[0]["age_s"] == 3220 and "age_s" not in out[1]


def test_posix_top_cpu_attributes_session_and_repo_through_ancestors(monkeypatch, tmp_path):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions",
                        lambda: {10: {"sessionId": "abcdef123456", "cwd": str(repo)}})
    rows = [{"pid": 11, "ppid": 10, "comm": "node", "pcpu": 90.0, "rss_mb": 1},
            {"pid": 12, "ppid": 1, "comm": "other", "pcpu": 5.0, "rss_mb": 1}]
    top = capacity_probe._posix_top_cpu(rows)
    assert top[0] == {"pid": 11, "comm": "node", "pcpu": 90.0, "session": "abcdef12", "repo": "myrepo"}
    assert (top[1]["session"], top[1]["repo"]) == ("?", "?")


def test_windows_top_cpu_cold_start_takes_a_second_sample_and_holds_state(monkeypatch):
    calls = []

    def fake(prev, n, **k):
        calls.append(dict(prev))
        if not prev:
            return [], {"t": 1.0, "cpu": {}}
        return [{"pid": 7, "ppid": 3, "pcpu": 40.0, "comm": "w.exe"}], {"t": 2.0, "cpu": {7: (0, 1)}}

    monkeypatch.setattr(capacity_probe.box_load, "windows_top_processes", fake)
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {3: {"sessionId": "s" * 12, "cwd": ""}})
    monkeypatch.setattr(capacity_probe.gpu_sample, "host_system", lambda: "Windows")
    monkeypatch.setattr(capacity_probe.time, "sleep", lambda s: None)
    monkeypatch.setattr(capacity_probe, "_WIN_PREV", {})
    top = capacity_probe._top_cpu()
    assert len(calls) == 2
    assert top == [{"pid": 7, "comm": "w.exe", "pcpu": 40.0, "session": "ssssssss", "repo": "?"}]
    assert capacity_probe._WIN_PREV == {"t": 2.0, "cpu": {7: (0, 1)}}
    capacity_probe._top_cpu()
    assert len(calls) == 3


def test_top_cpu_never_raises(monkeypatch):
    monkeypatch.setattr(capacity_probe.gpu_sample, "host_system", lambda: "Linux")
    monkeypatch.setattr(capacity_probe, "_linux_proc_rows", lambda: 1 / 0)
    assert capacity_probe._top_cpu() == []


def test_extras_are_attributed_apart_so_a_reordering_attribute_cannot_leak_them(monkeypatch):
    monkeypatch.setattr(capacity_probe.box_load, "read_sessions", lambda: {})
    real = capacity_probe.box_load.attribute
    monkeypatch.setattr(capacity_probe.box_load, "attribute", lambda p, m, s: list(reversed(real(p, m, s))))
    hot = [_ps(500 + i, 1, "busy", 90.0 - i, 5) for i in range(capacity_probe.TOP_N)]
    top = capacity_probe._posix_top_cpu(hot + [_ps(300, 1, "python", 0.4, 3220)])
    assert sorted(e["pid"] for e in top) == sorted([300] + [r["pid"] for r in hot])


def test_long_lived_tree_age_matches_idle_dwell():
    assert capacity_probe.LONG_LIVED_TREE_AGE_S == capacity_probe.fleet_balance.IDLE_DWELL_S


def test_read_jobs_marks_ledger_rows_and_leaves_out_another_boxs(tmp_path, monkeypatch):
    from coordinator_core.group_em import box_registry, capacity_admit

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    local = box_registry.ensure_identity(tmp_path)
    path = capacity_admit.grants_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    capacity_admit._write_rows(path, [
        {"run": "here", "box_id": local, "granted_at": time.time(), "ram_mb": 5},
        {"run": "far", "box_id": "mini", "granted_at": time.time()},
    ])
    assert [(j["run"], j["ram_mb"], j["granted"]) for j in capacity_probe.read_jobs()] == [("here", 5, True)]
