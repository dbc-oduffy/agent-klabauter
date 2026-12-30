import json
import threading
import time

import pytest

from coordinator_core import _settings_home
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import engine_record_home as erh
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import live_run_index as idx
from coordinator_core.ops.dispatch_emit import live_run_writes
from coordinator_core.ops.dispatch_emit.tests.split_overlap_fixture import restamp_claim


@pytest.fixture(autouse=True)
def _isolated_machine_local(tmp_path, monkeypatch):
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def test_index_path_is_under_settings_home_not_git(tmp_path):
    root = _root(tmp_path)
    assert idx.index_path(root) == erh.engine_record_dir(root) / idx.INDEX_FILE
    assert not (root / ".git") in idx.index_path(root).parents


def test_legacy_fallback_read_then_store_moves_to_new_location(tmp_path):
    root = _root(tmp_path)
    legacy = root / ".git" / idx.INDEX_FILE
    legacy.write_text(
        json.dumps({"schema": idx.SCHEMA, "runs": {"old": {"footprint": ["a.py"], "minted_at": 1.0}}}),
        encoding="utf-8",
    )
    assert idx.read(root, 1000) == {"old": frozenset({"a.py"})}
    assert not idx.index_path(root).exists()
    idx.add(root, "new", 2.0)
    assert idx.index_path(root).is_file()
    assert idx.read(root, 1000) == {"old": frozenset({"a.py"}), "new": None}
    legacy.unlink()
    assert idx.read(root, 1000) == {"old": frozenset({"a.py"}), "new": None}


def test_new_file_wins_over_legacy_and_legacy_never_written(tmp_path):
    root = _root(tmp_path)
    legacy = root / ".git" / idx.INDEX_FILE
    before = json.dumps({"schema": idx.SCHEMA, "runs": {"old": {"footprint": None, "minted_at": 1.0}}})
    legacy.write_text(before, encoding="utf-8")
    idx.add(root, "n1", 1.0)
    idx.remove(root, "old")
    assert idx.read(root, 1000) == {"n1": None}
    assert legacy.read_text(encoding="utf-8") == before


def test_add_stage_remove_read(tmp_path):
    root = _root(tmp_path)
    assert idx.add(root, "r1", 1.0)
    assert idx.read(root, 1000) == {"r1": None}
    idx.stage(root, "r1", ["a/b.py", "c.py", "c.py"])
    idx.add(root, "r2", 2.0)
    got = idx.read(root, 1000)
    assert got == {"r1": frozenset({"a/b.py", "c.py"}), "r2": None}
    assert idx.read(root, 1000, exclude_run_id="r1") == {"r2": None}
    idx.remove(root, "r1")
    assert idx.read(root, 1000) == {"r2": None}


def test_add_keeps_existing_footprint(tmp_path):
    root = _root(tmp_path)
    idx.stage(root, "r1", ["x.py"], minted_at=1.0)
    idx.add(root, "r1", 9.0)
    assert idx.read(root, 1000) == {"r1": frozenset({"x.py"})}


def test_missing_without_common_dir_or_file(tmp_path):
    assert idx.read(tmp_path, 1000) is hrr.MISSING
    assert idx.add(tmp_path, "r", 1.0) is False
    assert idx.read(_root(tmp_path), 1000) is hrr.MISSING


def test_overlap_equals_live_run_writes(tmp_path):
    root = _root(tmp_path)
    fps = {"r1": ["src/a.py", "docs"], "r2": ["other/z.py"], "r3": ["src"]}
    for rid, fp in fps.items():
        idx.stage(root, rid, fp, minted_at=1.0)
    idx.add(root, "r4", 1.0)
    index = idx.read(root, 1000)
    direct = {k: (frozenset(v) if v else None) for k, v in fps.items()}
    direct["r4"] = None
    for writes in (["src/a.py"], ["src/q.py"], ["docs/x.md"], ["nothing"], ["src"], []):
        assert idx.overlaps(writes, index) == live_run_writes.overlaps(writes, direct)
    assert idx.overlaps(["src/a.py"], index) == {"r1": ["src/a.py"], "r3": ["src"]}


@pytest.mark.deliberate_wall_clock(reason="bounds a stalled index read that must degrade at its deadline")
def test_stalled_index_read(tmp_path, monkeypatch):
    root = _root(tmp_path)
    idx.add(root, "r1", 1.0)
    gate = threading.Event()
    monkeypatch.setattr(hrr, "_read_file", lambda p: (gate.wait(5), b"")[1])
    t0 = time.perf_counter()
    assert idx.read(root, 30) is hrr.STALLED
    assert time.perf_counter() - t0 < 1
    gate.set()
    time.sleep(0.1)


@pytest.mark.deliberate_wall_clock(reason="bounds a stalled index write that must degrade instead of hanging")
def test_stalled_index_write_degrades_instead_of_hanging(tmp_path, monkeypatch):
    """A write outliving the deadline returns False at the deadline; a second write while it is
    outstanding returns False at once; after the stall clears, writes land again."""
    root = _root(tmp_path)
    assert idx.add(root, "r0", 1.0) is True
    gate = threading.Event()
    real = hrr.atomic_write_bytes
    monkeypatch.setattr(hrr, "atomic_write_bytes", lambda p, d, **kw: (gate.wait(5), real(p, d, **kw))[1])
    monkeypatch.setattr(idx, "WRITE_DEADLINE_MS", 50.0)
    t0 = time.perf_counter()
    assert idx.add(root, "r1", 1.0) is False
    assert time.perf_counter() - t0 < 1
    t1 = time.perf_counter()
    assert idx.add(root, "r2", 1.0) is False
    assert time.perf_counter() - t1 < 0.04
    gate.set()
    time.sleep(0.3)
    monkeypatch.setattr(hrr, "atomic_write_bytes", real)
    assert idx.add(root, "r3", 1.0) is True
    assert "r3" in idx.read(root, 2000)


def test_run_is_stale_needs_dead_owner_and_old_activity(tmp_path, monkeypatch):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    root = _root(tmp_path)
    run_token.mint(root, "r1", "scratch/w.mjs", session_id="s1")
    minted = run_token._read_rec(root, "r1")["minted_at"]
    day = idx.STALE_RUN_SECONDS
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert idx.run_is_stale(root, "r1", now=minted + day + 1)
    assert not idx.run_is_stale(root, "r1", now=minted + day - 1)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    assert not idx.run_is_stale(root, "r1", now=minted + day + 1)
    assert not idx.run_is_stale(root, "unknown", now=minted + day + 1)


def _staged_run(root, run_id, session_id, *, halted=False, stage="staged"):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    run_token.mint(root, run_id, "scratch/w.mjs", session_id=session_id)
    record = warp_live._ask_record_dir(root, run_id)
    record.mkdir(parents=True, exist_ok=True)
    (record / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    if halted:
        (record / "halted.json").write_text(json.dumps({"status": "paused"}), encoding="utf-8")


def test_run_is_abandoned_needs_staged_unhalted_dead_known_owner(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    _staged_run(root, "dead", "s1")
    _staged_run(root, "halted", "s1", halted=True)
    _staged_run(root, "minted", "s1", stage="minted")
    _staged_run(root, "ownerless", None)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert idx.run_is_abandoned(root, "dead")
    assert idx.run_holds_no_claim(root, "dead")
    assert not idx.run_is_abandoned(root, "halted")
    assert not idx.run_is_abandoned(root, "minted")
    assert not idx.run_is_abandoned(root, "ownerless")
    assert not idx.run_is_abandoned(root, "unknown")
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    assert not idx.run_is_abandoned(root, "dead")
    assert not idx.run_holds_no_claim(root, "dead")


def _stage_only_run(root, run_id, **stage):
    from coordinator_core import warp_live

    record = warp_live._ask_record_dir(root, run_id)
    record.mkdir(parents=True, exist_ok=True)
    (record / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def test_stage_only_run_holds_no_claim_when_owner_exited_and_activity_old(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    old = _iso(time.time() - idx.STALE_RUN_SECONDS - 3600)
    fresh = _iso(time.time() - 60)
    _stage_only_run(root, "dead", session_id="s1", stage="executing", last_activity_at=old)
    _stage_only_run(root, "fresh", session_id="s1", stage="executing", last_activity_at=fresh)
    _stage_only_run(root, "nameless", stage="executing", last_activity_at=old)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert idx.run_holds_no_claim(root, "dead")
    assert not idx.run_holds_no_claim(root, "fresh")
    assert not idx.run_holds_no_claim(root, "nameless")
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    assert not idx.run_holds_no_claim(root, "dead")


def test_stage_stamp_stands_in_for_minted_at(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    old = _iso(time.time() - idx.STALE_RUN_SECONDS - 3600)
    _stage_only_run(root, "started", session_id="s1", stage="executing", started_at=old)
    _stage_only_run(root, "staged", session_id="s1", stage="staged", staged_at=_iso(time.time() - 60))
    seen = []
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: seen.append(m) or True)
    assert idx.run_is_stale(root, "started")
    assert idx.run_is_abandoned(root, "staged")
    assert abs(seen[0] - (time.time() - idx.STALE_RUN_SECONDS - 3600)) < 5
    assert abs(seen[1] - (time.time() - 60)) < 5


def test_claim_ignores_an_abandoned_peer_and_refuses_a_live_one(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    _staged_run(root, "peer", "s1")
    assert idx.claim(root, "peer", ["a.py"]) == {}
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    assert idx.claim(root, "mine", ["a.py"]) == {"peer": ["a.py"]}
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert idx.claim(root, "mine", ["a.py"]) == {}


def _landing_run(root, run_id, *, last_activity_at):
    """A staged run whose claimed token is past its deadline and held by a live pid."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    token = run_token.mint(root, run_id, "scratch/w.mjs", session_id="s1")
    record = warp_live._ask_record_dir(root, run_id)
    record.mkdir(parents=True, exist_ok=True)
    (record / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "session_id": "s1", "last_activity_at": last_activity_at}), encoding="utf-8"
    )
    assert run_token.redeem(root, run_id, token, "scratch/w.mjs", budget_secs=600.0)
    restamp_claim(root, run_id)


def test_a_landing_run_keeps_its_claim_until_it_goes_stale(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    _landing_run(root, "recent", last_activity_at=_iso(time.time() - 60))
    _landing_run(root, "old", last_activity_at=_iso(time.time() - idx.STALE_RUN_SECONDS - 3600))
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert not idx.run_holds_no_claim(root, "recent")
    assert idx.run_holds_no_claim(root, "old")
    assert idx.claim(root, "recent", ["a.py"]) == {}
    assert idx.claim(root, "mine", ["a.py"]) == {"recent": ["a.py"]}


def test_a_claim_whose_record_cannot_be_read_still_holds(tmp_path, monkeypatch):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    root = _root(tmp_path)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    _landing_run(root, "r1", last_activity_at=_iso(time.time() - 60))
    claimed = run_token._record_path(root, "r1", claimed=True)
    read = run_token._read
    monkeypatch.setattr(run_token, "_read", lambda p: run_token._unread_record(p) if p == claimed else read(p))
    assert run_token.is_unreadable(run_token._read_rec(root, "r1", claimed=True))
    assert not idx.run_holds_no_claim(root, "r1")


def test_a_claim_with_a_dead_holder_holds_no_claim(tmp_path, monkeypatch):
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    root = _root(tmp_path)
    _landing_run(root, "r1", last_activity_at=_iso(time.time() - 60))
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    assert not idx.run_holds_no_claim(root, "r1")
    monkeypatch.setattr(run_token, "_holder_alive", lambda pid: False)
    assert idx.run_holds_no_claim(root, "r1")


def test_release_returns_the_marker_count(tmp_path):
    root = _root(tmp_path)
    assert idx.claim(root, "r1", ["a.py", "b.py"]) == {}
    assert idx.release(root, "r1") == 2
    assert idx.release(root, "r1") == 0


def test_large_claim_skips_markers_yet_still_refuses_and_is_refused(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = _root(tmp_path)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    big = [f"f{i}.py" for i in range(idx.MARKER_CLAIM_MAX_PATHS + 1)]
    _staged_run(root, "big", "s1")
    assert idx.claim(root, "big", big) == {}
    assert idx.release(root, "big") == 0
    assert idx.claim(root, "small", ["f3.py"]) == {"big": ["f3.py"]}
    assert idx.claim(root, "other", ["unrelated.py"]) == {}
    assert idx.claim(root, "big2", big) == {"big": sorted(big)}


def _git(root, *args):
    import subprocess

    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _hand_landed_repo(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    root = tmp_path
    _git(root, "init", "-q")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    _staged_run(root, "r1", "s1")
    record = warp_live._ask_record_dir(root, "r1")
    (record / "manifest.json").write_text(json.dumps({"head_sha": base, "rows": [{"writes": ["a.txt"]}]}), encoding="utf-8")
    assert idx.stage(root, "r1", ["a.txt"])
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    return root


def test_run_whose_footprint_was_hand_landed_holds_no_claim(tmp_path, monkeypatch):
    root = _hand_landed_repo(tmp_path, monkeypatch)
    assert not idx.run_is_stale(root, "r1")
    assert not idx.run_holds_no_claim(root, "r1")
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    _git(root, "commit", "-aqm", "hand land")
    assert idx.run_is_stale(root, "r1")
    assert idx.run_holds_no_claim(root, "r1")
    assert idx.claim(root, "r2", ["a.txt"]) == {}


def test_hand_landed_run_with_a_live_fire_still_holds_its_claim(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    root = _hand_landed_repo(tmp_path, monkeypatch)
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    _git(root, "commit", "-aqm", "hand land")
    monkeypatch.setattr(halted_run, "fire_live", lambda r, rid: True)
    assert not idx.run_is_stale(root, "r1")
