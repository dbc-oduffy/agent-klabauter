"""Tests for coordinator_core.group_em.capacity_admit; every case writes under tmp_path only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry, capacity_record
from coordinator_core.group_em import capacity_admit as ca

NOW = 1_000_000.0


@pytest.fixture(autouse=True)
def _this_box_is_machine_a(monkeypatch, tmp_path):
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "machine-a")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))


def _sample(vram_total=32768, vram_used=6144, ram_avail=55_000, cores=24, load=10.0, jobs=None, **extra):
    s = {
        "box_id": "machine-a",
        "os": "Windows",
        "cores_logical": cores,
        "load_pct": load,
        "ram_total_mb": 131_072,
        "ram_avail_mb": ram_avail,
        "gpus": [{"index": 0, "name": "5090", "vram_total_mib": vram_total, "vram_used_mib": vram_used, "util_pct": 1}],
        "jobs": jobs or [],
        "stale": False,
        "age_s": 5.0,
    }
    s.update(extra)
    return s


def test_32gb_box_with_6gb_used_grants_a_20gb_job() -> None:
    reply = ca.decide(_sample(), {"vram_mib": 20000, "ram_mb": 8000, "cores": 2}, [], now=NOW)
    assert reply["grant"] is True and reply["short"] == []
    assert reply["headroom"]["vram_mib"] == 32768 - 6144
    assert reply["peak_basis"] == "measured" and reply["gpu_index"] == 0


def test_two_jobs_whose_summed_peaks_fit_both_grant_and_the_third_refuses_naming_vram(tmp_path: Path) -> None:
    sample = _sample()
    peak = {"vram_mib": 10000, "ram_mb": 4000, "cores": 1}
    first = ca.admit("r1", "t", sample, peak, home=tmp_path, now=NOW)
    second = ca.admit("r2", "t", sample, peak, home=tmp_path, now=NOW)
    third = ca.admit("r3", "t", sample, peak, home=tmp_path, requester_sid="s3", priority="high", now=NOW)
    assert first["grant"] and second["grant"]
    assert second["headroom"]["vram_mib"] == 32768 - 6144 - 10000
    assert third["grant"] is False
    assert third["short"][0]["resource"] == "vram"
    assert third["short"][0]["need"] == 10000 and third["short"][0]["free"] == 32768 - 6144 - 20000
    assert [r["run"] for r in ca.read_held(sample, tmp_path, NOW)] == ["r1", "r2"]


def test_no_reply_carries_a_slot_field(tmp_path: Path) -> None:
    sample = _sample()
    replies = [
        ca.decide(sample, {"vram_mib": 1}, [], now=NOW),
        ca.decide(sample, {"vram_mib": 10**9}, [], now=NOW),
        ca.decide(sample, None, [], now=NOW),
        ca.admit("r", "t", sample, {"vram_mib": 1}, home=tmp_path, now=NOW),
    ]
    for reply in replies:
        assert "slot" not in json.dumps(reply).lower()


def test_refusal_names_every_short_axis_with_need_and_free() -> None:
    sample = _sample(ram_avail=1000, load=100.0, cores=4)
    reply = ca.decide(sample, {"vram_mib": 40000, "ram_mb": 2000, "cores": 3}, [], now=NOW)
    assert [s["resource"] for s in reply["short"]] == ["vram", "ram"]
    assert reply["short"][1] == {"resource": "ram", "need": 2000.0, "free": 1000.0}


def test_unmeasured_peak_refuses_as_measurement_unless_declared() -> None:
    sample = _sample()
    refused = ca.decide(sample, None, [], now=NOW)
    assert refused["grant"] is False
    assert refused["short"] == [{"resource": "measurement", "reason": "no_measured_peak"}]
    declared = ca.decide(sample, None, [], declared={"vram_mib": 4000}, now=NOW)
    assert declared["grant"] is True and declared["peak_basis"] == "declared"
    measured_wins = ca.decide(sample, {"vram_mib": 100}, [], declared={"vram_mib": 10**9}, now=NOW)
    assert measured_wins["grant"] is True and measured_wins["peak_basis"] == "measured"


def test_stale_sample_refuses_as_measurement() -> None:
    reply = ca.decide(_sample(stale=True), {"vram_mib": 1}, [], now=NOW)
    assert reply["grant"] is False and reply["short"] == [{"resource": "measurement", "reason": "no_fresh_sample"}]


def test_gpu_unavailable_names_vram_with_the_reason_and_ram_only_jobs_still_grant() -> None:
    sample = _sample()
    sample.pop("gpus")
    sample["gpu_unavailable"] = "nvml-absent"
    vram = ca.decide(sample, {"vram_mib": 100}, [], now=NOW)
    assert vram["short"] == [{"resource": "vram", "need": 100.0, "free": None, "reason": "nvml-absent"}]
    assert ca.decide(sample, {"ram_mb": 100}, [], now=NOW)["grant"] is True


def test_gpu_rows_without_used_vram_name_the_unmeasured_usage() -> None:
    sample = _sample()
    sample["gpus"] = [{"index": 0, "vram_total_mib": 24576, "vram_used_mib": None, "util_pct": None, "unified": True}]
    reply = ca.decide(sample, {"vram_mib": 100}, [], now=NOW)
    assert reply["grant"] is False
    assert reply["short"] == [{"resource": "vram", "need": 100.0, "free": None, "reason": ca.GPU_USAGE_UNMEASURED}]


def test_a_running_grant_is_not_subtracted_twice(tmp_path: Path) -> None:
    peak = {"vram_mib": 20000}
    assert ca.admit("r1", "t", _sample(), peak, home=tmp_path, now=NOW)["grant"]
    assert ca.admit("r2", "t", _sample(), peak, home=tmp_path, now=NOW)["grant"] is False
    # r1 now runs: its VRAM is in vram_used, so the held row has nothing left to take.
    running = _sample(vram_used=6144 + 20000, jobs=[{"run": "r1", "job_type": "t"}])
    held = ca.read_held(running, tmp_path, NOW)
    assert [r["run"] for r in held] == ["r1"]
    reply = ca.decide(running, {"vram_mib": 1000}, held, now=NOW)
    assert reply["grant"] and reply["headroom"]["vram_mib"] == 32768 - 6144 - 20000


@pytest.mark.parametrize("after_s", [601, 6 * 3600])
def test_age_never_ends_a_grant_with_a_live_owner_or_process(tmp_path: Path, monkeypatch, after_s: int) -> None:
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW - 5)
    monkeypatch.setattr(ca._LocalEvidence, "owner_alive", lambda self, row: True if row.get("requester_sid") else None)
    ca.admit("plain", "t", _sample(), {"vram_mib": 1000}, home=tmp_path, now=NOW, requester_sid="live")
    ca.admit("pid", "t", _sample(), {"vram_mib": 1000}, home=tmp_path, now=NOW, pid=4242)
    assert [r["run"] for r in ca.read_held(_sample(), tmp_path, NOW + after_s)] == ["plain", "pid"]
    assert not any("ttl_s" in r for r in ca._rows(ca.grants_path(tmp_path)))


def test_an_unpinned_row_of_the_old_build_keeps_its_expiry() -> None:
    old = [{"run": "o", "box_id": "machine-a", "granted_at": NOW, "ttl_s": 600.0, "ram_mb": 8000}]
    assert ca.retained(old, _sample(), NOW + 599) == old
    assert ca.retained(old, _sample(), NOW + 601) == []


def test_another_boxs_row_is_not_ended_by_local_evidence(monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    monkeypatch.setattr(ca._LocalEvidence, "owner_alive", lambda self, row: False)
    base = {"granted_at": NOW, "ram_mb": 1}
    rows = [
        {**base, "run": "pid", "pid": 4242}, {**base, "run": "owner", "owner_sid": "s"},
    ]
    sample = _sample(age_s=0.0)
    assert ca.retained([{**r, "box_id": "machine-a"} for r in rows], sample, NOW + 60) == []
    far = [{**r, "box_id": "mini"} for r in rows]
    assert ca.retained(far, sample, NOW + 60) == far


def test_a_stale_sample_or_a_ledger_row_read_back_is_no_evidence() -> None:
    seen = [{"run": "r", "box_id": "machine-a", "granted_at": NOW, "seen_running_at": NOW}]
    assert ca.retained(seen, _sample(stale=True), NOW + 900) == seen
    assert ca.retained(seen, _sample(jobs=[{"run": "r", "granted": True}]), NOW + 60) == seen
    fresh = [{"run": "r", "box_id": "machine-a", "granted_at": NOW}]
    assert ca.retained(fresh, _sample(jobs=[{"run": "r", "granted": True}]), NOW + 60) == fresh


def _post(home: Path, *lines: dict) -> None:
    import json

    ca._channel_path(home).parent.mkdir(parents=True, exist_ok=True)
    with open(ca._channel_path(home), "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(line) + "\n" for line in lines))


@pytest.mark.parametrize("owner", [None, "ended-cleanly"])
def test_a_grant_nobody_saw_start_lapses_without_a_registered_owner(tmp_path: Path, owner) -> None:
    ca.admit("r", "t", _sample(), {"ram_mb": 1}, home=tmp_path, now=NOW, requester_sid=owner)
    assert ca.read_held(_sample(), tmp_path, NOW + ca.UNSEEN_GRANT_S - 1)
    assert ca.read_held(_sample(), tmp_path, NOW + ca.UNSEEN_GRANT_S) == []


def test_progress_or_a_longer_window_keeps_an_unseen_far_grant() -> None:
    far = {"run": "r", "box_id": "mini", "granted_at": NOW, "ram_mb": 1}
    assert ca.retained([far], None, NOW + 2000) == []
    assert ca.retained([{**far, "progress_at": NOW + 1000}], None, NOW + 2000)
    assert ca.retained([{**far, "pid": 7, "window_s": 7200.0}], None, NOW + 7000)


def test_the_channel_ends_a_finished_job_and_keeps_a_running_one(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == 11)
    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW + 5)
    for run in ("ended", "dead", "runs", "older-end"):
        ca.admit(run, "t", _sample(), {"ram_mb": 1}, home=tmp_path, now=NOW)
    start = {"phase": "START", "session_id": "s", "ts": NOW + 5, "create_time": NOW + 5}
    _post(
        tmp_path, {"phase": "END", "run": "older-end", "ts": NOW - 50}, {**start, "run": "ended", "pids": [11]},
        {**start, "run": "dead", "pids": [12]}, {**start, "run": "runs", "pids": [11]},
        {"phase": "END", "session_id": "s", "run": "ended", "ts": NOW + 9},
    )
    assert [r["run"] for r in ca.read_held({}, tmp_path, NOW + 60)] == ["runs", "older-end"]
    assert [r["run"] for r in ca.read_held({}, tmp_path, NOW + 90000)] == ["runs"]


def test_a_sample_that_lost_a_long_job_does_not_end_it(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    monkeypatch.setattr(ca, "_CHANNEL_TAIL_BYTES", 4096)
    ca.admit("long", "t", _sample(), {"ram_mb": 1}, home=tmp_path, now=NOW)
    ca.admit("x", "t", _sample(jobs=[{"run": "long"}], age_s=0.0), {"ram_mb": 1}, home=tmp_path, now=NOW + 5)
    start = {"phase": "START", "run": "long", "pids": [11], "ts": NOW + 1}
    _post(tmp_path, start, *({"phase": "START", "run": f"o{i}", "ts": NOW + 9, "pad": "x" * 90} for i in range(20)))
    lost = _sample(age_s=0.0)
    assert "long" in {r["run"] for r in ca.read_held(lost, tmp_path, NOW + 60)}
    _post(tmp_path, *({"phase": "START", "run": f"p{i}", "ts": NOW + 9, "pad": "x" * 90} for i in range(60)))
    assert "long" in {r["run"] for r in ca.read_held(lost, tmp_path, NOW + 60)}


def test_a_measured_jobs_vram_is_never_credited_to_its_neighbour(monkeypatch) -> None:
    monkeypatch.setattr(ca, "_booked_alive", lambda row: True)

    def left(m_index, s_base: int, used: int, m_then: int = 0) -> float:
        rows = [
            {"run": "M", "granted_at": NOW, "vram_mib": 8000, "gpu_index": m_index, "vram_used_at_grant_mib": 0},
            {"run": "S", "granted_at": NOW + 1, "vram_mib": 8000, "gpu_index": 0, "vram_used_at_grant_mib": s_base,
             "vram_by_run_at_grant": {"M": m_then}},
        ]
        sample = _sample(vram_used=used, jobs=[{"run": "M", "peak_vram_mib": 8000}, {"run": "S"}])
        return {r["run"]: r["vram_mib"] for r in ca.charged(rows, sample, NOW + 9)}["S"]

    assert left(0, 0, 8000) == left(None, 0, 8000) == 8000
    assert left(0, 8000, 16000, m_then=8000) == 0
    assert left(0, 8000, 16000) == 8000, "another program held the 8000 when S was granted"


def test_a_vram_grant_records_what_each_job_held_then(tmp_path: Path) -> None:
    sample = _sample(jobs=[{"run": "M", "peak_vram_mib": 3000}, {"run": "cpu", "peak_vram_mib": None}])
    ca.admit("S", "t", sample, {"vram_mib": 10}, home=tmp_path, now=NOW)
    assert ca._rows(ca.grants_path(tmp_path))[0]["vram_by_run_at_grant"] == {"M": 3000}


def test_an_old_start_of_the_same_name_never_ends_a_new_grant(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    _post(tmp_path, {"phase": "START", "run": "R", "pids": [12], "ts": NOW - 500})
    ca.admit("R", "t", _sample(), {"ram_mb": 1}, home=tmp_path, now=NOW)
    assert [r["run"] for r in ca.read_held({}, tmp_path, NOW + 60)] == ["R"]
    _post(tmp_path, {"phase": "START", "run": "R", "pids": [], "dead_pids": [13], "ts": NOW + 5})
    assert ca.read_held({}, tmp_path, NOW + 60) == []


@pytest.mark.parametrize("extra", [{}, {"pid": 4242}])
def test_a_far_jobs_open_start_holds_its_grant_for_a_day_and_its_end_frees_it(tmp_path: Path, extra: dict) -> None:
    row = {"run": "far", "box_id": "mini", "granted_at": NOW, "ram_mb": 1, **extra}
    _post(tmp_path, {"phase": "START", "run": "far", "pids": [11], "ts": NOW + 1, "drained_from": "mini"})
    channel = ca._channel_path(tmp_path)
    assert ca.retained([row], {}, NOW + 7200, channel) and ca.retained([row], {}, NOW + 90000, channel) == []
    _post(tmp_path, {"phase": "END", "run": "far", "ts": NOW + 9, "drained_from": "mini"})
    assert ca.retained([row], {}, NOW + 60, channel) == []


def test_decide_counts_every_row_it_is_given() -> None:
    old = [{"run": "g", "box_id": "machine-a", "granted_at": NOW, "ram_mb": 40000}]
    assert ca.decide(_sample(), {"ram_mb": 30000}, old, now=NOW + 7200)["grant"] is False


def test_process_use_is_read_before_the_ledger_lock(tmp_path: Path, monkeypatch) -> None:
    from contextlib import contextmanager

    order: list = []
    real = ca.holder_lock

    @contextmanager
    def lock(*a, **k):
        order.append("lock")
        with real(*a, **k):
            yield
        order.append("free")

    monkeypatch.setattr(ca, "holder_lock", lock)
    monkeypatch.setattr(ca, "_booked_alive", lambda row: True)
    monkeypatch.setattr(ca, "_observed_usage", lambda pid, now: order.append("usage") or {"ram_mb": 1.0})
    ca.admit("a", "t", _sample(), {"ram_mb": 5}, home=tmp_path, now=NOW, pid=4242)
    ca.admit("b", "t", _sample(), {"ram_mb": 5}, home=tmp_path, now=NOW)
    assert order == ["lock", "free", "usage", "lock", "free"]


def test_a_refused_re_ask_keeps_the_runs_earlier_grant(tmp_path: Path) -> None:
    ca.admit("r1", "t", _sample(), {"ram_mb": 1000}, home=tmp_path, now=NOW)
    assert ca.admit("r1", "t", _sample(), {"ram_mb": 10**9}, home=tmp_path, now=NOW + 1)["grant"] is False
    assert [r["ram_mb"] for r in ca.read_held(_sample(), tmp_path, NOW + 2)] == [1000]


def _gpu_grants(tmp_path: Path, monkeypatch) -> None:
    """Two started pid grants of 10000 MiB on one GPU, booked at 6144 and 9144 MiB used."""
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW - 5)
    for i, (run, used) in enumerate((("g1", 6144), ("g2", 9144))):
        assert ca.admit(run, "t", _sample(vram_used=used), {"vram_mib": 10000}, home=tmp_path, now=NOW + i, pid=4242 + i)["grant"]


def test_the_rise_in_used_vram_is_credited_once_for_the_group(tmp_path: Path, monkeypatch) -> None:
    _gpu_grants(tmp_path, monkeypatch)
    sample = _sample(vram_used=6144 + 12000)
    rows = ca.charged(ca.read_held(sample, tmp_path, NOW + 9), sample, NOW + 9)
    assert sum(r["vram_mib"] for r in rows) == pytest.approx(20000 - 12000)
    full = _sample(vram_used=6144 + 25000)
    assert sum(r["vram_mib"] for r in ca.charged(ca.read_held(full, tmp_path, NOW + 9), full, NOW + 9)) == 0


def test_a_runs_own_vram_figure_replaces_the_shared_credit(tmp_path: Path, monkeypatch) -> None:
    _gpu_grants(tmp_path, monkeypatch)
    sample = _sample(vram_used=6144 + 12000, jobs=[{"run": "g2", "peak_vram_mib": 9000}])
    rows = {r["run"]: r["vram_mib"] for r in ca.charged(ca.read_held(sample, tmp_path, NOW + 9), sample, NOW + 9)}
    assert rows == {"g1": pytest.approx(10000 - 3000), "g2": 1000}


def test_a_pid_bound_after_the_grant_is_not_read_as_recycled(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW + 300)
    ca.admit("r1", "t", _sample(), {"ram_mb": 1000}, home=tmp_path, now=NOW)
    ca.record_progress("r1", home=tmp_path, now=NOW + 310, pid=4242)
    assert [r["run"] for r in ca.read_held(_sample(), tmp_path, NOW + 9000)] == ["r1"]
    monkeypatch.setattr(record, "pid_create_time", lambda pid: NOW + 5000)
    assert ca.read_held(_sample(), tmp_path, NOW + 9000) == []


def test_refusal_appends_one_wait_row_keeping_first_since_and_grant_clears_it(tmp_path: Path) -> None:
    big = {"vram_mib": 99999}
    ca.admit("r9", "t", _sample(), big, home=tmp_path, requester_sid="s", priority="high", now=NOW)
    ca.admit("r9", "t", _sample(), big, home=tmp_path, requester_sid="s", priority="high", now=NOW + 60)
    waits = ca.read_waits(tmp_path, NOW + 61)
    box = _sample().get("box_id")
    assert waits == [
        {"run": "r9", "job_type": "t", "box_id": box, "requester_sid": "s", "priority": "high", "since": NOW, "seen_at": NOW + 60,
         "vram_mib": 99999.0}
    ]
    assert ca.admit("r9", "t", _sample(), {"vram_mib": 1}, home=tmp_path, now=NOW + 90)["grant"]
    assert ca.read_waits(tmp_path, NOW + 91) == []


def test_wait_row_expires_unless_the_run_keeps_asking(tmp_path: Path) -> None:
    big = {"vram_mib": 99999}
    ca.admit("gone", "t", _sample(), big, home=tmp_path, now=NOW)
    ca.admit("live", "t", _sample(), big, home=tmp_path, now=NOW + ca.WAIT_TTL_S - 1)
    assert {w["run"] for w in ca.read_waits(tmp_path, NOW + ca.WAIT_TTL_S - 2)} == {"gone", "live"}
    assert {w["run"] for w in ca.read_waits(tmp_path, NOW + ca.WAIT_TTL_S + 1)} == {"live"}
    ca.admit("other", "t", _sample(), big, home=tmp_path, now=NOW + ca.WAIT_TTL_S + 1)
    assert {w["run"] for w in ca.read_waits(tmp_path, NOW + ca.WAIT_TTL_S + 1)} == {"live", "other"}
    assert "gone" not in tmp_path.joinpath("state/group-em/box/capacity-waits.jsonl").read_text()


def test_two_gpus_grant_on_the_freest_and_held_rows_follow_their_gpu(tmp_path: Path) -> None:
    sample = _sample()
    sample["gpus"] = [
        {"index": 0, "vram_total_mib": 24000, "vram_used_mib": 20000},
        {"index": 1, "vram_total_mib": 24000, "vram_used_mib": 2000},
    ]
    first = ca.admit("a", "t", sample, {"vram_mib": 20000}, home=tmp_path, now=NOW)
    assert first["grant"] and first["gpu_index"] == 1
    second = ca.admit("b", "t", sample, {"vram_mib": 3000}, home=tmp_path, now=NOW)
    assert second["grant"] and second["gpu_index"] == 0 and second["headroom"]["vram_mib"] == 4000


def test_decision_reads_a_stamped_record_end_to_end(tmp_path: Path) -> None:
    capacity_record.stamp(_sample(), tmp_path, now=NOW)
    record = capacity_record.read({"box_id": "machine-a", "root": tmp_path}, now=NOW + 5)
    reply = ca.admit("r", "t", record, {"vram_mib": 20000, "ram_mb": 8000}, home=tmp_path, now=NOW + 5)
    assert reply["grant"] is True and reply["recorded"] is True


def test_ledger_failure_refuses_unrecorded_and_never_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    reply = ca.admit("r", "t", _sample(), {"vram_mib": 1}, home=blocker, now=NOW)
    assert reply["grant"] is False and reply["recorded"] is False
    assert reply["short"] == [{"resource": "measurement", "reason": "ledger_unavailable"}]


def _booked(tmp_path: Path, run: str = "b1", **kw) -> None:
    reply = ca.admit(run, "t", _sample(), {"vram_mib": 1000}, home=tmp_path, now=NOW, pid=4242, **kw)
    assert reply["grant"] and reply["recorded"]


def test_booking_fields_land_on_the_row_and_absent_ones_stay_absent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(ca, "_booked_alive", lambda row: True)
    _booked(tmp_path, pid_started_at=123.0, owner_sid="sid", window_s=900.0, expected_rate=2.5, rate_unit="files/s")
    ca.admit("plain", "t", _sample(), {"vram_mib": 1000}, home=tmp_path, now=NOW)
    rows = {r["run"]: r for r in ca._rows(ca.grants_path(tmp_path))}
    assert {k: rows["b1"][k] for k in ("pid", "pid_started_at", "owner_sid", "window_s", "expected_rate", "rate_unit")} == {
        "pid": 4242, "pid_started_at": 123.0, "owner_sid": "sid", "window_s": 900.0, "expected_rate": 2.5, "rate_unit": "files/s",
    }
    assert not {"pid", "owner_sid", "window_s", "expected_rate", "rate_unit"} & set(rows["plain"])
    assert [r["run"] for r in ca.read_booked(tmp_path)] == ["b1"]  # the plain grant is not pid-booked


def test_booked_window_has_a_default(tmp_path: Path) -> None:
    _booked(tmp_path)
    assert ca.read_booked(tmp_path)[0]["window_s"] == ca.GRANT_TTL_S


def test_booked_row_survives_a_later_admit_after_start_and_after_ten_minutes(
    tmp_path: Path, monkeypatch
) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    _booked(tmp_path)
    running = _sample(vram_used=6144 + 1000, jobs=[{"run": "b1", "job_type": "t"}])
    later = NOW + ca.GRANT_TTL_S + 10
    reply = ca.admit("r2", "t", running, {"vram_mib": 1000}, home=tmp_path, now=later)
    assert reply["grant"]
    assert [r["run"] for r in ca.read_booked(tmp_path)] == ["b1"]
    assert [r["run"] for r in ca.read_held(running, tmp_path, later)] == ["b1", "r2"]
    assert reply["headroom"]["vram_mib"] == 32768 - 6144 - 1000


def test_booked_row_is_dropped_once_its_pid_is_gone(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    _booked(tmp_path)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    ca.admit("r2", "t", _sample(jobs=[{"run": "b1"}]), {"vram_mib": 1000}, home=tmp_path, now=NOW + ca.GRANT_TTL_S + 10)
    assert ca.read_booked(tmp_path) == []


def test_record_progress_updates_the_booked_row_and_refuses_an_unknown_run(tmp_path: Path) -> None:
    _booked(tmp_path)
    assert ca.record_progress("b1", 40.0, tmp_path, now=NOW + 5) == {"updated": True, "run": "b1"}
    row = ca.read_booked(tmp_path)[0]
    assert row["progress"] == 40.0 and row["progress_at"] == NOW + 5
    assert ca.record_progress("nope", 1.0, tmp_path)["reason"] == "no_grant"


def test_booked_row_with_a_reused_pid_is_dropped_and_a_matching_start_is_kept(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    _booked(tmp_path, pid_started_at=1000.0)
    later = NOW + ca.GRANT_TTL_S + 10

    monkeypatch.setattr(record, "pid_create_time", lambda pid: 1000.5)
    ca.admit("r2", "t", _sample(jobs=[{"run": "b1"}]), {"vram_mib": 1000}, home=tmp_path, now=later)
    assert [r["run"] for r in ca.read_booked(tmp_path)] == ["b1"]

    monkeypatch.setattr(record, "pid_create_time", lambda pid: 5000.0)
    ca.admit("r3", "t", _sample(jobs=[{"run": "b1"}]), {"vram_mib": 1000}, home=tmp_path, now=later)
    assert ca.read_booked(tmp_path) == []


def _book_running(tmp_path: Path, monkeypatch, *, alive: bool, observed) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: alive)
    monkeypatch.setattr(ca, "_observed_usage", lambda pid, now: observed)
    first = ca.admit("b1", "t", _sample(), {"ram_mb": 8000}, home=tmp_path, now=NOW, pid=4242)
    assert first["grant"] and first["recorded"]


def test_started_booked_grant_is_charged_only_its_unmet_remainder(tmp_path: Path, monkeypatch) -> None:
    # b1 already uses 7500 MB: the sample's ram_avail includes them.
    _book_running(tmp_path, monkeypatch, alive=True, observed={"ram_mb": 7500.0})
    sample = _sample(ram_avail=5000, load=50.0)
    held = ca.read_held(sample, tmp_path, NOW + 1)
    assert [r["run"] for r in held] == ["b1"]
    reply = ca.decide(sample, {"ram_mb": 4000}, held, now=NOW + 1)
    assert reply["grant"] is True
    assert reply["headroom"]["ram_mb"] == 5000 - 500
    assert ca._rows(ca.grants_path(tmp_path))[0]["ram_mb"] == 8000  # the ledger row keeps the full peak


def test_unobservable_and_unstarted_grants_keep_their_full_charge(tmp_path: Path, monkeypatch) -> None:
    sample = _sample(ram_avail=5000, load=50.0)
    peak = {"ram_mb": 4000}
    _book_running(tmp_path, monkeypatch, alive=True, observed=None)
    assert ca.decide(sample, peak, ca.read_held(sample, tmp_path, NOW + 1), now=NOW + 1)["grant"] is False

    plain = [{"run": "p", "granted_at": NOW, "ram_mb": 8000}]
    assert ca.decide(sample, peak, plain, now=NOW + 1)["grant"] is False


def test_started_grant_charges_its_whole_vram_until_the_gpu_shows_a_rise(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    monkeypatch.setattr(ca, "_observed_usage", lambda pid, now: {"ram_mb": 0.0})
    ca.admit("b1", "t", _sample(), {"vram_mib": 20000}, home=tmp_path, now=NOW, pid=4242)
    reply = ca.decide(_sample(), {"vram_mib": 10000}, ca.read_held(_sample(), tmp_path, NOW + 1), now=NOW + 1)
    assert reply["grant"] is False and reply["short"][0]["resource"] == "vram"


def test_a_birthless_booking_whose_pid_was_born_after_the_grant_is_a_recycled_pid(monkeypatch):
    """Machine-a 08:06Z: with-suite-mutex booking pid 30196, no pid_started_at, granted 08:06:09; the pid was
    reborn as conhost at 08:08:22 and the gate held every suite run behind it."""
    from coordinator_core.ask_spool import record
    from coordinator_core.group_em import capacity_admit, session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
    row = {"pid": 30196, "granted_at": 1000.0, "job_type": "suite"}
    monkeypatch.setattr(record, "pid_create_time", lambda pid: 1133.0)
    assert capacity_admit._booked_alive(row) is False
    monkeypatch.setattr(record, "pid_create_time", lambda pid: 990.0)
    assert capacity_admit._booked_alive(row) is True
    monkeypatch.setattr(record, "pid_create_time", lambda pid: None)
    assert capacity_admit._booked_alive(row) is True
