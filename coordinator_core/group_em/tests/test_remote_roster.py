import json
from pathlib import Path

from coordinator_core.group_em import remote_roster as rr

NOW = 1000.0


def _write(tmp_path, box_id, **over):
    rec = {
        "box_id": box_id,
        "fetched_at": NOW - 5,
        "ok": True,
        "sessions": [
            {"session_id": "s1", "name": "n", "cwd": "c", "status": "idle", "address": "a"}
        ],
    }
    rec.update(over)
    p = rr.snapshot_path(tmp_path, box_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec), encoding="utf-8")
    return p


def _read(tmp_path, **kw):
    return rr.read_snapshot(tmp_path, now=NOW, local_id="box-me", **kw)


def test_fresh_snapshot_reachable(tmp_path):
    _write(tmp_path, "box-a")
    out = _read(tmp_path)
    assert out["box-a"]["reachable"] is True
    assert out["box-a"]["sessions"][0]["session_id"] == "s1"


def test_stale_snapshot_unreachable(tmp_path):
    _write(tmp_path, "box-a", fetched_at=NOW - rr.SNAPSHOT_TTL_S - 1)
    assert _read(tmp_path)["box-a"] == {"reachable": False, "sessions": []}


def test_ok_false_and_unreadable_unreachable(tmp_path):
    _write(tmp_path, "box-a", ok=False)
    p = _write(tmp_path, "box-b")
    p.write_text("{not json", encoding="utf-8")
    out = _read(tmp_path)
    assert out["box-a"]["reachable"] is False
    assert out["box-b"]["reachable"] is False


def test_local_box_skipped_and_missing_dir_empty(tmp_path):
    assert _read(tmp_path) == {}
    _write(tmp_path, "box-me")
    assert _read(tmp_path) == {}


def test_read_snapshot_never_spawns(tmp_path, monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    _write(tmp_path, "box-a")
    assert _read(tmp_path)["box-a"]["reachable"] is True


# ---- refresh ----

import subprocess  # noqa: E402

from coordinator_core.group_em import box_registry  # noqa: E402
from coordinator_core.group_em import box_transport  # noqa: E402
import pytest  # noqa: E402


_SSH_BOXES = [
    {"box_id": bid, "transport": {"kind": "ssh", "host": "h", "invoke": "/x/coordinator-invoke"}}
    for bid in ("box-s", "box-ssh")
]


@pytest.fixture(autouse=True)
def _ssh_registration(monkeypatch, tmp_path):
    """box_transport admits only boxes found in the box registry, and takes locks and rate tokens."""
    monkeypatch.setattr(box_registry, "lock_dir", lambda home=None: tmp_path / "box-locks")
    real_read = box_registry.read_boxes

    def read_boxes(directory=None):
        # Only box_transport's registration check passes no directory; every other caller keeps the real read.
        return real_read(directory) if directory is not None else [dict(b) for b in _SSH_BOXES]

    monkeypatch.setattr(box_registry, "read_boxes", read_boxes)
    box_transport._reset_limits()
    yield
    box_transport._reset_limits()


def _primary(tmp_path):
    d = tmp_path / "primary" / "state" / "group-em"
    d.mkdir(parents=True)
    return d


def _row(sid, **over):
    r = {"session_id": sid, "name": "n-" + sid, "cwd": "/c", "status": "idle", "address": "a", "pid": 9}
    r.update(over)
    return r


def _fs_box(tmp_path, directory, box_id="box-a", published=True, fetched_at=NOW - 5):
    root = tmp_path / box_id
    ident = root / "state" / "group-em" / "box.json"
    ident.parent.mkdir(parents=True, exist_ok=True)
    ident.write_text(json.dumps({"box_id": box_id}), encoding="utf-8")
    box_registry.register(root, {}, directory)
    if published:
        p = rr.snapshot_path(root / "state" / "group-em", box_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"box_id": box_id, "fetched_at": fetched_at, "ok": True, "sessions": [_row("s1")]}),
            encoding="utf-8",
        )
    return next(b for b in box_registry.read_boxes(directory) if b["box_id"] == box_id)


def test_refresh_fs_box_copies_published_roster(tmp_path):
    d = _primary(tmp_path)
    box = _fs_box(tmp_path, d)
    assert rr.refresh_box(d, box, now=NOW) is True
    out = rr.read_snapshot(d, now=NOW, local_id="box-me")
    assert out["box-a"]["reachable"] is True
    assert out["box-a"]["sessions"] == [
        {"session_id": "s1", "name": "n-s1", "cwd": "/c", "status": "idle", "address": "a", "role": None, "headless": None}
    ]


def test_fs_box_without_fresh_publish_is_unreachable_and_keeps_prior(tmp_path):
    d = _primary(tmp_path)
    box = _fs_box(tmp_path, d)
    assert rr.refresh_box(d, box, now=NOW)
    stale = _fs_box(tmp_path, d, fetched_at=NOW - 1000)
    assert rr.refresh_box(d, stale, now=NOW + 1) is False
    raw = json.loads(rr.snapshot_path(d, "box-a").read_text(encoding="utf-8"))
    assert raw["ok"] is False
    assert [s["session_id"] for s in raw["sessions"]] == ["s1"]
    assert rr.read_snapshot(d, now=NOW + 1, local_id="box-me")["box-a"]["reachable"] is False


def test_ssh_box_through_injected_runner(tmp_path):
    d = _primary(tmp_path)
    box = {"box_id": "box-s", "transport": {"kind": "ssh", "host": "h", "invoke": "/x/coordinator-invoke"}}
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        body = {"rows": [_row("r1"), _row("r2")]}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")

    assert rr.refresh_box(d, box, now=NOW, runner=runner) is True
    assert len(calls) == 1
    out = rr.read_snapshot(d, now=NOW, local_id="box-me")
    assert [s["session_id"] for s in out["box-s"]["sessions"]] == ["r1", "r2"]
    assert "pid" not in out["box-s"]["sessions"][0]


def test_failing_ssh_box_writes_ok_false_without_raising(tmp_path):
    d = _primary(tmp_path)
    box = {"box_id": "box-s", "transport": {"kind": "ssh", "host": "h", "invoke": "/x/coordinator-invoke"}}

    def good(argv, timeout):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"rows": [_row("r1")]}), stderr="")

    def bad(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    assert rr.refresh_box(d, box, now=NOW, runner=good)
    assert rr.refresh_box(d, box, now=NOW + 1, runner=bad) is False
    raw = json.loads(rr.snapshot_path(d, "box-s").read_text(encoding="utf-8"))
    assert raw["ok"] is False
    assert [s["session_id"] for s in raw["sessions"]] == ["r1"]
    assert rr.read_snapshot(d, now=NOW + 1, local_id="box-me")["box-s"]["reachable"] is False


def test_refresh_box_dispatches_through_select(tmp_path, monkeypatch):
    from coordinator_core.group_em import node_transport

    d = _primary(tmp_path)
    seen = []

    class T:
        kind = "other"

        def list_sessions(self, box, run=None):
            return {"ok": True, "box_id": box["box_id"], "sessions": [_row("t1")]}

    def fake_select(box, directory=None, runner=None):
        seen.append((box["box_id"], directory))
        return T()

    monkeypatch.setattr(node_transport, "select", fake_select)
    assert rr.refresh_box(d, {"box_id": "box-t"}, now=NOW) is True
    assert seen == [("box-t", d)]
    assert [s["session_id"] for s in rr.read_snapshot(d, now=NOW, local_id="x")["box-t"]["sessions"]] == ["t1"]


def test_unknown_transport_kind_writes_ok_false(tmp_path):
    d = _primary(tmp_path)
    box = {"box_id": "box-u", "transport": {"kind": "carrier-pigeon"}}
    assert rr.refresh_box(d, box, now=NOW) is False
    assert json.loads(rr.snapshot_path(d, "box-u").read_text(encoding="utf-8"))["ok"] is False


def test_refresh_on_node_without_primary_role_fetches_every_peer(tmp_path):
    # A roaming node: its own registry holds an fs peer and an ssh peer; neither is a "primary".
    d = tmp_path / "roamer" / "state" / "group-em"
    fs = _fs_box(tmp_path, d, box_id="box-home")
    box_registry.register(
        tmp_path / "unreachable",
        {},
        d,
        box_id="box-ssh",
        transport={"kind": "ssh", "host": "h", "invoke": "/x/coordinator-invoke"},
    )

    def runner(argv, timeout):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"rows": [_row("r1")]}), stderr="")

    res = rr.refresh(d, now=NOW, runner=runner, local_sessions=[_row("m1")], local_id="box-roamer")
    assert res == {"box-home": True, "box-ssh": True, "box-roamer": True}
    assert fs["box_id"] == "box-home"
    assert set(rr.read_snapshot(d, now=NOW, local_id="box-roamer")) == {"box-home", "box-ssh"}


def test_refresh_box_never_raises_on_malformed_box(tmp_path):
    assert rr.refresh_box(_primary(tmp_path), {}, now=NOW) is False


def test_publish_local_writes_fs_source(tmp_path):
    d = _primary(tmp_path)
    assert rr.publish_local(d, [_row("m1")], now=NOW, local_id="box-me") is True
    raw = json.loads(rr.snapshot_path(d, "box-me").read_text(encoding="utf-8"))
    assert raw["ok"] is True and raw["sessions"][0]["session_id"] == "m1"
    assert rr.read_snapshot(d, now=NOW, local_id="box-me") == {}


def test_published_snapshot_carries_role(tmp_path):
    d = _primary(tmp_path)
    rows = [_row("m1", role="em"), _row("m2", role="other")]
    assert rr.publish_local(d, rows, now=NOW, local_id="box-me") is True
    raw = json.loads(rr.snapshot_path(d, "box-me").read_text(encoding="utf-8"))
    assert {s["session_id"]: s["role"] for s in raw["sessions"]} == {"m1": "em", "m2": "other"}


def test_publish_drops_subagent_and_worker_leg_rows(tmp_path):
    d = _primary(tmp_path)
    rows = [_row("m1", role="em"), _row("m2", role="subagent"), _row("m3", role="worker_leg"), _row("m4")]
    assert rr.publish_local(d, rows, now=NOW, local_id="box-me") is True
    raw = json.loads(rr.snapshot_path(d, "box-me").read_text(encoding="utf-8"))
    assert sorted(s["session_id"] for s in raw["sessions"]) == ["m1", "m4"]


def test_prior_subagent_row_never_becomes_ended(tmp_path):
    d = _primary(tmp_path)
    path = rr.snapshot_path(d, "box-me")
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = {"box_id": "box-me", "fetched_at": NOW - 60, "ok": True, "ended": [],
             "sessions": [_row("sub1", role="subagent", pid=999999999)]}
    path.write_text(json.dumps(prior), encoding="utf-8")
    assert rr.publish_local(d, [_row("m1", role="em")], now=NOW, local_id="box-me") is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["ended"] == [] and not raw.get("pending_end")


def test_publish_local_skips_unidentified_box(tmp_path):
    assert rr.publish_local(_primary(tmp_path), [_row("m1")], now=NOW, local_id="local") is False


def test_refresh_due_and_refresh_run_once_per_interval(tmp_path):
    d = _primary(tmp_path)
    box = _fs_box(tmp_path, d)
    assert rr.refresh_due(d, now=NOW, local_id="box-me") is True
    res = rr.refresh(d, now=NOW, local_sessions=[_row("m1")], local_id="box-me")
    assert res == {"box-a": True, "box-me": True}
    assert rr.refresh_due(d, now=NOW + 1, local_id="box-me") is False
    assert rr.refresh(d, now=NOW + 1, local_id="box-me") == {}
    assert rr.refresh_due(d, now=NOW + rr.REFRESH_INTERVAL_S + 1, local_id="box-me") is True
    assert box["box_id"] == "box-a"


def _published(d, box_id="box-me"):
    return json.loads(rr.snapshot_path(d, box_id).read_text(encoding="utf-8"))


def _alive_only(monkeypatch, alive):
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid in alive)


def test_published_row_carries_pid(tmp_path):
    d = _primary(tmp_path)
    assert rr.publish_local(d, [_row("m1", pid=4242)], now=NOW, local_id="box-me")
    assert _published(d)["sessions"][0]["pid"] == 4242


def test_leaving_roster_with_dead_pid_lands_in_ended(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, {9})
    rr.publish_local(d, [_row("m1", pid=7), _row("m2", pid=9)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 10, local_id="box-me")
    raw = _published(d)
    assert raw["ended"] == [{"session_id": "m1", "ended_at": NOW + 10, "signal": "pid_dead"}]
    assert [p["session_id"] for p in raw["pending_end"]] == ["m2"]
    assert rr.read_snapshot(d, now=NOW + 10, local_id="x")["box-me"]["ended"] == raw["ended"]


def test_live_pid_absent_is_not_ended_then_judged_again(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, {9})
    rr.publish_local(d, [_row("m2", pid=9)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 10, local_id="box-me")
    assert _published(d)["ended"] == []
    rr.publish_local(d, [], now=NOW + 20, local_id="box-me")
    assert _published(d)["ended"] == []
    _alive_only(monkeypatch, set())
    rr.publish_local(d, [], now=NOW + 30, local_id="box-me")
    raw = _published(d)
    assert [(e["session_id"], e["signal"]) for e in raw["ended"]] == [("m2", "pid_dead")]
    assert "pending_end" not in raw


def test_pid_none_row_with_existing_cwd_never_ended(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, set())
    rr.publish_local(d, [_row("f1", pid=None, cwd=str(tmp_path))], now=NOW, local_id="box-me")
    for i in (1, 2, 3):
        rr.publish_local(d, [], now=NOW + i, local_id="box-me")
    raw = _published(d)
    assert raw["ended"] == []
    assert [p["session_id"] for p in raw["pending_end"]] == ["f1"]


def test_pid_none_row_with_gone_root_is_ended_root_gone(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, set())
    gone = tmp_path / "worktree-gone"
    rr.publish_local(d, [_row("f1", pid=None, cwd=str(gone))], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 1, local_id="box-me")
    assert [(e["session_id"], e["signal"]) for e in _published(d)["ended"]] == [("f1", "root_gone")]


def test_live_pid_with_gone_cwd_is_not_ended(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, {9})
    rr.publish_local(d, [_row("m1", pid=9, cwd=str(tmp_path / "gone"))], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 1, local_id="box-me")
    assert _published(d)["ended"] == []


def test_returning_session_leaves_pending_and_ended(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    _alive_only(monkeypatch, {9})
    rr.publish_local(d, [_row("m1", pid=9)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 1, local_id="box-me")
    rr.publish_local(d, [_row("m1", pid=9)], now=NOW + 2, local_id="box-me")
    raw = _published(d)
    assert raw["ended"] == [] and "pending_end" not in raw


def test_ended_and_pending_expire_after_ttl(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    ttl = rr.ENDED_TTL_S
    _alive_only(monkeypatch, {9})
    rr.publish_local(d, [_row("dead", pid=7), _row("live", pid=9)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 1, local_id="box-me")
    assert [e["session_id"] for e in _published(d)["ended"]] == ["dead"]
    rr.publish_local(d, [], now=NOW + 1 + ttl + 1, local_id="box-me")
    raw = _published(d)
    assert raw["ended"] == [] and "pending_end" not in raw


def test_ttl_constant_lives_here_and_publish_never_loads_watch(tmp_path):
    import sys

    sys.modules.pop("coordinator_core.group_em.watch", None)
    assert rr.ENDED_TTL_S == 7 * 24 * 3600
    assert rr.publish_local(_primary(tmp_path), [], now=NOW, local_id="box-me") is True
    assert "coordinator_core.group_em.watch" not in sys.modules


def test_ended_carries_through_fs_mirror_and_ok_false(tmp_path, monkeypatch):
    d = _primary(tmp_path)
    box = _fs_box(tmp_path, d, published=False)
    far = rr.snapshot_path(Path(box["root"]) / "state" / "group-em", "box-a")
    far.parent.mkdir(parents=True, exist_ok=True)
    ended = [{"session_id": "s9", "ended_at": NOW - 1, "signal": "pid_dead"}]
    far.write_text(
        json.dumps({"box_id": "box-a", "fetched_at": NOW - 5, "ok": True, "sessions": [], "ended": ended}),
        encoding="utf-8",
    )
    assert rr.refresh_box(d, box, now=NOW) is True
    assert rr.read_snapshot(d, now=NOW, local_id="box-me")["box-a"]["ended"] == ended
    far.unlink()
    assert rr.refresh_box(d, box, now=NOW + 1) is False
    assert _published(d, "box-a")["ended"] == ended


def test_transport_face_rows_are_not_top_level():
    assert rr.is_top_level_row(_row("m1")) is True
    assert rr.is_top_level_row(_row("peer-unimatrix-transport-x-41156")) is False
    assert rr.is_top_level_row(_row("m2", name="unimatrix-transport-x-on-y")) is False
    assert rr.is_top_level_row(_row("m3", transport=True)) is False
    assert rr.is_top_level_row({"sessionId": "peer-unimatrix-transport-x-1"}) is False
    assert rr.is_top_level_row(_row("m4", name="unimatrix-transporter")) is True


def test_is_transport_face_names_each_face_and_spares_roles_and_sessions():
    assert rr.is_transport_face(_row("peer-unimatrix-transport-x-41156")) is True
    assert rr.is_transport_face(_row("m2", name="unimatrix-transport-x-on-y")) is True
    assert rr.is_transport_face(_row("m3", transport=True)) is True
    assert rr.is_transport_face({"sessionId": "peer-unimatrix-transport-x-1"}) is True
    assert rr.is_transport_face(_row("m1")) is False
    assert rr.is_transport_face(_row("m4", name="unimatrix-transporter")) is False
    assert rr.is_transport_face(_row("m5", role="subagent")) is False
    assert rr.is_top_level_row(_row("m5", role="subagent")) is False
    assert rr.is_transport_face("not-a-row") is False


def test_publish_local_drops_transport_face_rows(tmp_path):
    d = _primary(tmp_path)
    rows = [_row("m1"), _row("peer-unimatrix-transport-x-41156"), _row("m3", name="unimatrix-transport-x-on-y")]
    assert rr.publish_local(d, rows, now=NOW, local_id="box-me") is True
    assert [s["session_id"] for s in _published(d)["sessions"]] == ["m1"]


def test_publish_due_writes_when_absent_or_stale_and_skips_when_fresh(tmp_path, monkeypatch):
    from coordinator_core.session import peer_roster
    import dataclasses

    @dataclasses.dataclass
    class _R:
        session_id: str
        name: str = "n"
        cwd: str = "/c"
        status: str = "idle"
        address: str = "a"
        role: str = None
        pid: int = 9

    monkeypatch.setattr(peer_roster, "build_roster", lambda box_wide=False: [_R("m1"), _R("peer-unimatrix-transport-z-1")])
    d = _primary(tmp_path)
    assert rr.publish_due(d, now=NOW, local_id="box-me") is True
    raw = _published(d)
    assert "ended" in raw and [s["session_id"] for s in raw["sessions"]] == ["m1"]
    assert rr.publish_due(d, now=NOW + 1, local_id="box-me") is False
    assert _published(d)["fetched_at"] == NOW
    assert rr.publish_due(d, now=NOW + rr.REFRESH_INTERVAL_S + 1, local_id="box-me") is True
    assert rr.publish_due(d, now=NOW, local_id="local") is False
    assert _published(d)["fetched_at"] == NOW + rr.REFRESH_INTERVAL_S + 1


def test_publish_due_builds_the_harness_roster_once_on_stale_and_never_on_fresh_or_given_rows(tmp_path, monkeypatch):
    from coordinator_core.session import peer_roster

    calls = []
    monkeypatch.setattr(peer_roster, "build_roster", lambda box_wide=False: calls.append(box_wide) or [])
    d = _primary(tmp_path)
    assert rr.publish_due(d, now=NOW, local_id="box-me") is True
    assert calls == [True]
    assert rr.publish_due(d, now=NOW + 1, local_id="box-me") is False
    assert calls == [True]
    stale = NOW + rr.REFRESH_INTERVAL_S + 1
    assert rr.publish_due(d, now=stale, local_id="box-me", sessions=[_row("m1")]) is True
    assert calls == [True]
    assert [s["session_id"] for s in _published(d)["sessions"]] == ["m1"]


def test_publish_due_on_a_stale_snapshot_with_given_rows_does_not_rebuild(tmp_path, monkeypatch):
    from coordinator_core.session import peer_roster

    def _no_respawn(*_a, **_k):
        raise AssertionError("publish_due rebuilt the roster for given rows")

    monkeypatch.setattr(peer_roster, "build_roster", _no_respawn)
    d = _primary(tmp_path)
    assert rr.publish_due(d, now=NOW, local_id="box-me", sessions=[_row("m0")]) is True
    stale = NOW + rr.REFRESH_INTERVAL_S + 1
    rows = [_row(f"m{i}") for i in range(200)]
    assert rr.publish_due(d, now=stale, local_id="box-me", sessions=rows) is True
    assert len(_published(d)["sessions"]) == 200


def test_publish_marks_a_session_whose_own_transcript_is_headless(tmp_path, monkeypatch):
    from coordinator_core.group_em import read_pass

    monkeypatch.setattr(read_pass, "is_headless_worker_peer", lambda a, *x, **k: a == "w1")
    d = _primary(tmp_path)
    assert rr.publish_local(d, [_row("w1"), _row("e1")], now=NOW, local_id="box-me") is True
    raw = json.loads(rr.snapshot_path(d, "box-me").read_text(encoding="utf-8"))
    assert {s["session_id"]: s["headless"] for s in raw["sessions"]} == {"w1": True, "e1": None}


def test_publish_leaves_rows_unmarked_when_the_transcript_read_raises(tmp_path, monkeypatch):
    from coordinator_core.group_em import read_pass

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(read_pass, "is_headless_worker_peer", boom)
    d = _primary(tmp_path)
    assert rr.publish_local(d, [_row("w1")], now=NOW, local_id="box-me") is True
    raw = json.loads(rr.snapshot_path(d, "box-me").read_text(encoding="utf-8"))
    assert raw["sessions"][0]["headless"] is None


def test_headless_marker_survives_the_fs_refresh_copy_and_old_box_rows_read_unmarked(tmp_path):
    d = _primary(tmp_path)
    box = _fs_box(tmp_path, d)
    p = rr.snapshot_path(Path(box["root"]) / "state" / "group-em", "box-a")
    p.write_text(
        json.dumps({"box_id": "box-a", "fetched_at": NOW - 5, "ok": True,
                    "sessions": [_row("w1", headless=True), _row("old")]}),
        encoding="utf-8",
    )
    assert rr.refresh_box(d, box, now=NOW) is True
    out = rr.read_snapshot(d, now=NOW, local_id="box-me")["box-a"]["sessions"]
    assert {s["session_id"]: s.get("headless") for s in out} == {"w1": True, "old": None}


def _linux_transcript(config_dir, sid, entrypoint):
    d = config_dir / "projects" / "-home-example-operator-dev-example-game-workbench-repo"
    d.mkdir(parents=True, exist_ok=True)
    line = {"type": "attachment", "uuid": "u1", "timestamp": "2026-12-03T10:00:00Z",
            "cwd": "/home/example-operator/dev/example-game-workbench-repo", "entrypoint": entrypoint}
    (d / f"{sid}.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")


def test_publish_marks_an_sdk_cli_session_on_a_linux_shaped_projects_path(tmp_path, monkeypatch):
    from coordinator_core.group_em import read_pass

    read_pass._HEADLESS_VERDICTS.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "dot-claude"))
    _linux_transcript(tmp_path / "dot-claude", "w-sdk", "sdk-cli")
    _linux_transcript(tmp_path / "dot-claude", "e-cli", "cli")
    d = _primary(tmp_path)
    assert rr.publish_local(d, [_row("w-sdk"), _row("e-cli")], now=NOW, local_id="box-me") is True
    assert {s["session_id"]: s["headless"] for s in _published(d)["sessions"]} == {"w-sdk": True, "e-cli": None}
    read_pass._HEADLESS_VERDICTS.clear()


def test_worker_first_published_unmarked_is_marked_headless_in_ended_at_departure(tmp_path, monkeypatch):
    from coordinator_core.group_em import read_pass

    read_pass._HEADLESS_VERDICTS.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "dot-claude"))
    _alive_only(monkeypatch, set())
    d = _primary(tmp_path)
    rr.publish_local(d, [_row("w-sdk", pid=7), _row("e-cli", pid=8)], now=NOW, local_id="box-me")
    assert all(s["headless"] is None for s in _published(d)["sessions"])
    _linux_transcript(tmp_path / "dot-claude", "w-sdk", "sdk-cli")
    _linux_transcript(tmp_path / "dot-claude", "e-cli", "cli")
    rr.publish_local(d, [], now=NOW + 10, local_id="box-me")
    ended = {e["session_id"]: e for e in _published(d)["ended"]}
    assert ended["w-sdk"]["headless"] is True
    assert "headless" not in ended["e-cli"]
    box = rr.read_snapshot(d, now=NOW + 10, local_id="x")["box-me"]
    assert {e["session_id"]: e.get("headless") for e in box["ended"]} == {"w-sdk": True, "e-cli": None}
    read_pass._HEADLESS_VERDICTS.clear()


def test_departed_row_marked_headless_keeps_its_mark_without_a_transcript(tmp_path, monkeypatch):
    _alive_only(monkeypatch, set())
    d = _primary(tmp_path)
    rr.publish_local(d, [_row("w1", pid=7, headless=True)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 10, local_id="box-me")
    assert _published(d)["ended"] == [
        {"session_id": "w1", "ended_at": NOW + 10, "signal": "pid_dead", "headless": True}
    ]


def test_pending_departure_carries_the_headless_mark_until_it_is_ended(tmp_path, monkeypatch):
    _alive_only(monkeypatch, {7})
    d = _primary(tmp_path)
    rr.publish_local(d, [_row("w1", pid=7, headless=True)], now=NOW, local_id="box-me")
    rr.publish_local(d, [], now=NOW + 10, local_id="box-me")
    assert _published(d)["pending_end"][0]["headless"] is True
    _alive_only(monkeypatch, set())
    rr.publish_local(d, [], now=NOW + 20, local_id="box-me")
    assert _published(d)["ended"][0]["headless"] is True
