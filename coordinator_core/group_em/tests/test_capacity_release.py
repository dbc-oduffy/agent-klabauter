"""Tests for coordinator_core.group_em.capacity_release; every case writes under tmp_path only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.group_em import capacity_admit as ca
from coordinator_core.group_em import capacity_release as cr

GEM = {"session_id": "gem", "live": True}
FAR_ROOT = "/far/settings-root"


def _spawn_and_reap() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def _row(run, box="local", **extra) -> dict:
    return {"run": run, "job_type": "t", "box_id": box, "granted_at": time.time(), "ttl_s": 600.0,
            "ram_mb": 1000, "vram_mib": 10, "cores": 1, **extra}


def _ledger(home: Path) -> Path:
    return ca.grants_path(home)


def _put(home: Path, *rows: dict) -> Path:
    path = _ledger(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    return path


def _admission(home: Path, *lines: dict, spool: bool = False) -> None:
    name = "admission-spool.jsonl" if spool else "admission.jsonl"
    path = home / "state" / "group-em" / "box" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for ln in lines:
            fh.write(json.dumps(ln) + "\n")


def _start(run, sid="s1", pids=(), ts=None, box="local") -> dict:
    return {"ts": time.time() if ts is None else ts, "phase": "START", "session_id": sid, "run": run,
            "pids": list(pids), "box_id": box}


def _end(run, sid="s1", pids=(), box="local") -> dict:
    return {"ts": time.time(), "phase": "END", "session_id": sid, "run": run, "pids": list(pids), "box_id": box}


def _far(home: Path) -> None:
    box_registry.register(FAR_ROOT, {"os": "Linux"}, directory=home / "state" / "group-em", box_id="far-box",
                          transport={"kind": "ssh", "host": "far.example.net"})


def rel(home: Path, run="go-a", box="local", **kw) -> dict:
    kw.setdefault("holder", {})
    return cr.release(run, box, home=home, **kw)


def test_withdraw_removes_only_the_exact_row_and_reads_the_box_back(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"), _row("go-a", box="other-box"))
    keep = [ln for ln in path.read_text().splitlines() if '"go-a"' not in ln or "other-box" in ln]
    out = rel(tmp_path, caller_sid="me")
    assert out["ok"] is True and out["released"] is True and out["box_id"] == "local"
    assert [r["run"] for r in out["remaining"]] == ["go-b"]
    assert out["totals"]["ram_mb"] == 1000
    assert path.read_text().splitlines() == keep
    assert [r["run"] for r in ca.read_held(None, tmp_path) if r["box_id"] == "local"] == ["go-b"]


def test_a_repeat_is_already_absent_and_changes_nothing(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"))
    rel(tmp_path, caller_sid="me")
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="me")
    assert out["ok"] is True and out["released"] is False and out["reason"] == "already_absent"
    assert [r["run"] for r in out["remaining"]] == ["go-b"]
    assert path.read_bytes() == before


def test_no_matching_row_reads_neither_holder_nor_channel(tmp_path: Path, monkeypatch) -> None:
    _put(tmp_path, _row("go-b"))
    monkeypatch.setattr(cr, "_lookup_holder", lambda *a: pytest.fail("holder read"))
    monkeypatch.setattr(cr, "_admission_lines", lambda *a: pytest.fail("channel read"))
    out = cr.release("go-a", "local", caller_sid="me", home=tmp_path)
    assert out["reason"] == "already_absent"


def test_the_owner_needs_no_holder_lookup(tmp_path: Path, monkeypatch) -> None:
    _put(tmp_path, _row("go-a", owner_sid="me"))
    monkeypatch.setattr(cr, "_lookup_holder", lambda *a: pytest.fail("holder read"))
    assert cr.release("go-a", "local", caller_sid="me", home=tmp_path)["released"] is True


@pytest.mark.parametrize("caller", ["stranger", "", None])
def test_an_unauthorized_caller_leaves_the_ledger_bytes(tmp_path: Path, caller) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid=caller)
    assert out["ok"] is False and out["reason"] == "not_authorized"
    assert path.read_bytes() == before


def test_the_live_group_em_and_the_requester_may_withdraw(tmp_path: Path) -> None:
    _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b", requester_sid="req"))
    assert rel(tmp_path, caller_sid="gem", holder=GEM)["released"] is True
    assert rel(tmp_path, "go-b", caller_sid="req")["released"] is True
    _put(tmp_path, _row("go-a"))
    assert rel(tmp_path, caller_sid="gem", holder={"session_id": "gem", "live": False})["reason"] == "not_authorized"


def test_a_live_booked_pid_refuses_a_withdraw(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me", pid=os.getpid()))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="me")
    assert out["reason"] == "started" and path.read_bytes() == before


def test_an_open_start_refuses_and_a_closed_one_does_not(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    _admission(tmp_path, _start("go-a"))
    before = path.read_bytes()
    assert rel(tmp_path, caller_sid="me")["reason"] == "started" and path.read_bytes() == before
    _admission(tmp_path, _end("go-a"))
    assert rel(tmp_path, caller_sid="me")["released"] is True


def test_a_spooled_start_refuses_a_withdraw(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    _admission(tmp_path, _start("go-a"), spool=True)
    before = path.read_bytes()
    assert rel(tmp_path, caller_sid="me")["reason"] == "started" and path.read_bytes() == before


def test_an_unreadable_channel_is_start_unknown(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    (tmp_path / "state" / "group-em" / "box" / "admission.jsonl").mkdir(parents=True)
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="me")
    assert out["ok"] is False and out["reason"] == "start_unknown" and path.read_bytes() == before


def test_end_with_every_pid_gone_releases(tmp_path: Path) -> None:
    _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"))
    out = rel(tmp_path, caller_sid="me", event="end", pids=[_spawn_and_reap()])
    assert out["released"] is True and [r["run"] for r in out["remaining"]] == ["go-b"]


def test_end_with_a_live_pid_keeps_the_grant(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="me", event="end", pids=[os.getpid()])
    assert out["reason"] == "pid_alive" and path.read_bytes() == before


def test_end_with_no_known_pid_is_unverified(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    assert rel(tmp_path, caller_sid="me", event="end")["reason"] == "end_unverified"
    assert path.read_bytes() == before


def test_a_pidless_end_is_verified_from_the_start_line(tmp_path: Path) -> None:
    _put(tmp_path, _row("go-a"))
    _admission(tmp_path, _start("go-a", pids=[_spawn_and_reap()]))
    assert rel(tmp_path, caller_sid="s1", event="end")["released"] is True


def test_a_start_line_never_lets_another_session_end_an_owned_grant(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    _admission(tmp_path, _start("go-a", sid="stranger", pids=[_spawn_and_reap()]))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="stranger", event="end", pids=[_spawn_and_reap()])
    assert out["reason"] == "owner_mismatch" and path.read_bytes() == before


def _slot_start(run, sid="exec", pids=(), **extra) -> dict:
    return {**_start(run, sid=sid, pids=pids), "slot_id": run, **extra}


def test_a_slot_bound_start_session_ends_a_grant_it_does_not_own(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", requester_sid="placer"))
    _admission(tmp_path, _slot_start("go-a", pids=[_spawn_and_reap()]))
    out = rel(tmp_path, caller_sid="exec", event="end")
    assert out["ok"] is True and out["released"] is True and out["reason"] == "ended"
    assert path.read_text() == ""


def test_a_slot_bound_start_with_a_live_pid_is_pid_alive(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", requester_sid="placer"))
    _admission(tmp_path, _slot_start("go-a", pids=[os.getpid()]))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="exec", event="end")
    assert out["reason"] == "pid_alive" and path.read_bytes() == before


@pytest.mark.parametrize("start", [
    {**_start("go-a", sid="exec", pids=[1])},
    {**_start("go-a", sid="exec"), "slot_id": "go-a"},
    {**_start("go-a", sid="exec", pids=[1]), "slot_id": "other-run"},
])
def test_a_start_lacking_slot_or_pids_is_owner_mismatch(tmp_path: Path, start) -> None:
    path = _put(tmp_path, _row("go-a", requester_sid="placer"))
    _admission(tmp_path, start)
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="exec", event="end", pids=[_spawn_and_reap()])
    assert out["reason"] == "owner_mismatch" and path.read_bytes() == before


def test_the_executing_owner_may_not_withdraw(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", requester_sid="placer"))
    _admission(tmp_path, _slot_start("go-a", pids=[_spawn_and_reap()]))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="exec")
    assert out["reason"] == "not_authorized" and path.read_bytes() == before


def test_the_host_fqdn_and_the_local_hostname_resolve_the_box(tmp_path: Path, monkeypatch) -> None:
    _far(tmp_path)
    _put(tmp_path, _row("go-a", box="far-box", owner_sid="me"))
    assert rel(tmp_path, box="FAR.example.net", caller_sid="gem", holder=GEM)["box_id"] == "far-box"
    _put(tmp_path, _row("go-a", owner_sid="me"))
    monkeypatch.setattr(cr.socket, "gethostname", lambda: "mybox.lan.example.net")
    out = rel(tmp_path, box="mybox.lan.example.net", caller_sid="me")
    assert out["released"] is True and out["box_id"] == box_registry.local_box_id(tmp_path)
    assert rel(tmp_path, box="stranger.example.net", caller_sid="me")["reason"] == "unknown_box"


def test_two_concurrent_releases_remove_the_row_once_and_keep_the_neighbours(tmp_path: Path) -> None:
    neighbour = _row("go-b", owner_sid="other")
    path = _put(tmp_path, _row("go-a", owner_sid="me"), neighbour)
    kept = json.dumps(neighbour, sort_keys=True) + "\n"
    with ThreadPoolExecutor(2) as pool:
        outs = list(pool.map(lambda _: rel(tmp_path, caller_sid="me"), range(2)))
    assert sorted(o["reason"] for o in outs) == ["already_absent", "withdrawn"], outs
    assert path.read_text(encoding="utf-8") == kept


def test_a_start_pid_that_is_alive_keeps_the_grant(tmp_path: Path) -> None:
    _put(tmp_path, _row("go-a", owner_sid="me"))
    _admission(tmp_path, _start("go-a", pids=[os.getpid()], ts=time.time()))
    assert rel(tmp_path, caller_sid="me", event="end")["reason"] == "pid_alive"


def test_a_pid_born_after_the_start_line_is_a_recycled_one(tmp_path: Path) -> None:
    _put(tmp_path, _row("go-a", owner_sid="me"))
    _admission(tmp_path, _start("go-a", pids=[os.getpid()], ts=time.time() - 10_000_000))
    assert rel(tmp_path, caller_sid="me", event="end")["released"] is True


def test_a_booked_pid_the_end_does_not_name_is_a_mismatch(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me", pid=_spawn_and_reap()))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="me", event="end", pids=[_spawn_and_reap()])
    assert out["reason"] == "pid_mismatch" and path.read_bytes() == before


def test_an_end_by_another_session_is_an_owner_mismatch(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    out = rel(tmp_path, caller_sid="stranger", event="end", pids=[_spawn_and_reap()])
    assert out["reason"] == "owner_mismatch" and path.read_bytes() == before
    assert rel(tmp_path, caller_sid="gem", holder=GEM, event="end", pids=[_spawn_and_reap()])["released"] is True


def test_a_fleet_book_row_for_a_far_target_is_the_group_ems_to_withdraw(tmp_path: Path) -> None:
    _far(tmp_path)
    path = _put(tmp_path, _row("go-a", box="far-box", requester_sid="req"), _row("go-a", box="local"))
    before = path.read_bytes()
    out = rel(tmp_path, box="far-box", caller_sid="req")
    assert out["reason"] == "not_authorized" and out["start_evidence"] == "not_visible"
    assert path.read_bytes() == before
    out = rel(tmp_path, box="far-box", caller_sid="gem", holder=GEM)
    assert out["released"] is True and out["box_id"] == "far-box"
    assert [json.loads(ln)["box_id"] for ln in path.read_text().splitlines()] == ["local"]


def test_a_far_row_with_a_visible_start_refuses(tmp_path: Path) -> None:
    _far(tmp_path)
    _put(tmp_path, _row("go-a", box="far-box"))
    _admission(tmp_path, _start("go-a", box="far-box"))
    assert rel(tmp_path, box="far-box", caller_sid="gem", holder=GEM)["reason"] == "started"


def test_a_far_end_is_remote_unverified_until_its_end_line_is_in_the_channel(tmp_path: Path) -> None:
    _far(tmp_path)
    path = _put(tmp_path, _row("go-a", box="far-box", owner_sid="me"))
    before = path.read_bytes()
    out = rel(tmp_path, box="far-box", caller_sid="me", event="end", pids=[_spawn_and_reap()])
    assert out["reason"] == "remote_unverified" and path.read_bytes() == before
    _admission(tmp_path, _end("go-a", sid="me", box="far-box"))
    assert rel(tmp_path, box="far-box", caller_sid="me", event="end")["released"] is True


def test_a_far_end_line_naming_live_pids_does_not_verify(tmp_path: Path) -> None:
    _far(tmp_path)
    _put(tmp_path, _row("go-a", box="far-box", owner_sid="me"))
    _admission(tmp_path, _end("go-a", sid="me", pids=[4242], box="far-box"))
    assert rel(tmp_path, box="far-box", caller_sid="me", event="end")["reason"] == "remote_unverified"


def test_an_unknown_box_and_a_bad_param(tmp_path: Path) -> None:
    assert rel(tmp_path, box="nope", caller_sid="me")["reason"] == "unknown_box"
    assert rel(tmp_path, run="", caller_sid="me")["reason"] == "bad_param"
    assert rel(tmp_path, caller_sid="me", event="x")["reason"] == "bad_param"
    assert rel(tmp_path, caller_sid="me", pids=[True])["reason"] == "bad_param"


def test_a_lock_failure_is_never_ok(tmp_path: Path, monkeypatch) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()

    def boom(*a, **k):
        raise OSError("locked")

    monkeypatch.setattr(cr, "holder_lock", boom)
    out = rel(tmp_path, caller_sid="me")
    assert out["ok"] is False and out["released"] is False and out["reason"] == "ledger_unavailable"
    assert path.read_bytes() == before


def test_an_unreadable_ledger_is_not_already_absent(tmp_path: Path) -> None:
    _ledger(tmp_path).mkdir(parents=True)
    out = rel(tmp_path, caller_sid="me")
    assert out["ok"] is False and out["reason"] == "ledger_unavailable"


def test_a_malformed_line_survives_a_release(tmp_path: Path) -> None:
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    path.write_text("not json\n" + path.read_text(), encoding="utf-8")
    assert rel(tmp_path, caller_sid="me")["released"] is True
    assert path.read_text() == "not json\n"
