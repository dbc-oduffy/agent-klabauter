"""Pins `store_hygiene.status`, the owed/orphan/MIDX probes, the pack batch and the daily child on tmp_path fixtures."""

import json
import os
import stat
import struct
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup
from coordinator_core.git import pack_deletion_pause
from coordinator_core.git import store_hygiene as sh


@pytest.fixture(autouse=True)
def _unpaused(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests pin the unlink paths themselves; the paused behaviour is pinned in test_pack_deletion_pause."""
    monkeypatch.setattr(pack_deletion_pause, "PACK_DELETION_PAUSED", False)


pytestmark = pytest.mark.complete


def _store(tmp_path, packs: int = 0):
    pack_dir = tmp_path / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for i in range(packs):
        (pack_dir / f"pack-{i:040x}.idx").write_bytes(b"x")
        (pack_dir / f"pack-{i:040x}.pack").write_bytes(b"x")
    return pack_dir


def _midx(pack_dir, n) -> None:
    header = b"MIDX" + bytes([1, 1, 0, 0]) + struct.pack(">I", n)
    (pack_dir / "multi-pack-index").write_bytes(header + b"\0" * 32)


def test_no_midx_is_none(tmp_path: Path) -> None:
    _store(tmp_path, packs=3)
    s = sh.status(tmp_path)
    assert (s.pack_count, s.midx_pack_count) == (3, None)


def test_midx_covering_k_of_n(tmp_path: Path) -> None:
    pack_dir = _store(tmp_path, packs=5)
    _midx(pack_dir, 2)
    s = sh.status(tmp_path)
    assert (s.pack_count, s.midx_pack_count) == (5, 2)


def test_torn_or_foreign_header_is_none(tmp_path: Path) -> None:
    pack_dir = _store(tmp_path, packs=2)
    (pack_dir / "multi-pack-index").write_bytes(b"MIDX\x01\x01")
    assert sh.status(tmp_path).midx_pack_count is None
    (pack_dir / "multi-pack-index").write_bytes(b"NOPE" + b"\0" * 20)
    assert sh.status(tmp_path).midx_pack_count is None


def test_loose_estimate_scales_one_sampled_fanout(tmp_path: Path) -> None:
    _store(tmp_path)
    fan = tmp_path / "objects" / "00"
    fan.mkdir()
    for i in range(3):
        (fan / f"{i:038x}").write_bytes(b"x")
    (fan / f"{9:038x}.tmp123").write_bytes(b"x")
    s = sh.status(tmp_path)
    assert (s.loose_dirs_sampled, s.loose_estimate) == (1, 3 * 256)


def test_missing_store_is_zeroes(tmp_path: Path) -> None:
    assert sh.status(tmp_path / "absent") == sh.StoreHygiene(0, None, 1, 0)


def test_cli_prints_tuple_as_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pack_dir = _store(tmp_path / ".git", packs=2)
    _midx(pack_dir, 1)
    assert sh.main(["--repo", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pack_count"] == 2 and out["midx_pack_count"] == 1
    assert sh.main([]) == 2


def _repo(tmp_path, packs: int = 0, fresh_liveness: bool = True):
    from coordinator_core.ops.ceremony import housekeeping_liveness as hl

    repo = tmp_path / "repo"
    common = repo / ".git"
    pack_dir = _store(common, packs=packs)
    if packs:
        _midx(pack_dir, packs)
    if fresh_liveness:
        hl.stamp_liveness(str(repo), hl.GIT_MAINTENANCE)
    return repo, common


def test_no_commit_route_launcher_remains() -> None:
    assert not hasattr(sh, "maybe_refresh") and not hasattr(sh, "_fire_daily")


def test_healthy_store_owes_nothing(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=3)
    assert sh._owes_maintenance(repo, common) is False


def test_midx_lag_is_owed(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=sh.STALE_PACK_SLACK + 5)
    _midx(common / "objects" / "pack", 1)
    assert sh._owes_maintenance(repo, common) is True


def test_loose_growth_alone_is_owed(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=1)
    fan = common / "objects" / "00"
    fan.mkdir()
    for i in range(3):
        (fan / f"{i:038x}").write_bytes(b"x")
    assert sh._owes_maintenance(repo, common) is True


def test_stale_liveness_is_owed(tmp_path: Path) -> None:
    from coordinator_core.ops.ceremony import housekeeping_liveness as hl

    repo, common = _repo(tmp_path, packs=1)
    live = hl.liveness_path(str(repo))
    live.write_text(json.dumps({hl.GIT_MAINTENANCE: "2020-01-01T00:00:00Z"}), encoding="utf-8")
    assert sh._owes_maintenance(repo, common) is True


def test_daily_child_exits_early_when_nothing_is_owed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import git_maintenance as gm

    repo, common = _repo(tmp_path, packs=3)
    monkeypatch.setattr(sh, "_box_busy", lambda: False)
    monkeypatch.setattr(gm, "run_tier", lambda r, t, **kw: pytest.fail("tier ran with nothing owed"))
    assert sh._run_daily(repo) == 0


def test_daily_child_backs_off_on_a_busy_box_with_no_midx_upkeep_owed_and_keeps_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import git_maintenance as gm

    repo, common = _repo(tmp_path, packs=1)
    fan = common / "objects" / "00"
    fan.mkdir()
    for i in range(sh.STALE_LOOSE_SLACK // 256 + 1):
        (fan / f"{i:038x}").write_bytes(b"x")
    claim = common / "coordinator" / "store-hygiene.claim"
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.write_bytes(b"")
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    monkeypatch.setattr(gm, "run_tier", lambda r, t, **kw: pytest.fail("tier ran on a busy box"))
    assert sh._run_daily_outcome(repo) == (0, True)
    assert claim.exists()


def _record_tier(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ops import git_maintenance as gm

    calls: list = []
    monkeypatch.setattr(
        gm, "run_tier", lambda r, t, **kw: calls.append((t, kw.get("heavy", True))) or gm.MaintenanceResult(tier=t, ran=True)
    )
    return calls


def test_busy_box_with_a_midx_behind_runs_the_light_daily_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=sh.STALE_PACK_SLACK + 5)
    _midx(common / "objects" / "pack", 1)
    stamp = common / "coordinator" / "store-hygiene.last-batch"
    stamp.parent.mkdir()
    stamp.write_bytes(b"")
    old = time.time() - 100
    os.utime(stamp, (old, old))
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", False)]
    assert stamp.stat().st_mtime == pytest.approx(old, abs=2)


def test_busy_box_with_a_midx_naming_a_gone_pack_runs_the_light_daily_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=2)
    _plant_midx(common / "objects" / "pack", [f"pack-{i:040x}.idx" for i in range(3)])
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", False)]


def test_busy_box_runs_the_batch_past_pack_count_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=sh.PACK_COUNT_FORCE + 1)
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", True)]
    assert (common / "coordinator" / "store-hygiene.last-batch").exists()


def test_busy_box_runs_the_batch_once_the_last_batch_is_older_than_the_defer_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, common = _repo(tmp_path, packs=sh.CONSOLIDATE_MAX_PACKS + 3)
    stamp = common / "coordinator" / "store-hygiene.last-batch"
    stamp.parent.mkdir()
    stamp.write_bytes(b"")
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, True)
    assert calls == []
    old = time.time() - sh.CONSOLIDATE_MAX_DEFER_S - 5
    os.utime(stamp, (old, old))
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", True)]
    assert time.time() - stamp.stat().st_mtime < 60


def test_paused_busy_box_runs_light_and_never_forces_the_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack_deletion_pause, "PACK_DELETION_PAUSED", True)
    repo, common = _repo(tmp_path, packs=sh.PACK_COUNT_FORCE + 1)
    _midx(common / "objects" / "pack", 1)
    monkeypatch.setattr(sh, "_box_busy", lambda: True)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", False)]


def test_idle_box_runs_the_heavy_daily_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=sh.STALE_PACK_SLACK + 5)
    _midx(common / "objects" / "pack", 1)
    monkeypatch.setattr(sh, "_box_busy", lambda: False)
    calls = _record_tier(monkeypatch)
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == [("daily", True)]


def test_box_busy_reads_cpu_load(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.telemetry import host_sampler

    monkeypatch.setattr(host_sampler, "read_load", lambda: {"cpu_load": sh.BUSY_CPU_LOAD})
    assert sh._box_busy() is True
    monkeypatch.setattr(host_sampler, "read_load", lambda: {"cpu_load": 0.1})
    assert sh._box_busy() is False
    monkeypatch.setattr(host_sampler, "read_load", lambda: {"cpu_load": None})
    assert sh._box_busy() is False


def test_old_claim_is_reclaimed_and_young_claim_refuses(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=3)
    assert sh._claim(common) is True
    claim = common / "coordinator" / "store-hygiene.claim"
    old = time.time() - sh.CLAIM_INTERVAL_S - 5
    os.utime(claim, (old, old))
    assert sh._claim(common) is True
    assert sh._claim(common) is False


def test_concurrent_claims_produce_one_winner(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=3)
    barrier = threading.Barrier(8)
    wins = []

    def go() -> None:
        barrier.wait()
        wins.append(sh._claim(common))

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wins.count(True) == 1


def test_release_claim_lets_the_next_claim_win(tmp_path: Path) -> None:
    repo, common = _repo(tmp_path, packs=3)
    assert sh._claim(common) is True
    sh._release_claim(common)
    assert sh._claim(common) is True


def _common(tmp_path):
    """`<tmp>/.git` with a HEAD, enough for the object-store lock to find its repo."""
    common = tmp_path / ".git"
    common.mkdir(parents=True, exist_ok=True)
    if not (common / "HEAD").exists():
        (common / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return common


def _sized_packs(common, n, nbytes) -> list[tuple[str, bytes]]:
    import hashlib

    from coordinator_core.git import git_objects as go

    shas = []
    for i in range(n):
        body = os.urandom(nbytes)
        sha = hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()
        go._write_pack(common, {sha: (b"blob", body)})
        shas.append((sha, body))
    return shas


def test_pack_batch_leaves_packs_at_or_over_the_floor_alone(tmp_path: Path) -> None:
    common = _common(tmp_path)
    _sized_packs(common, sh.CONSOLIDATE_MAX_PACKS + 3, sh.CONSOLIDATE_SIZE_FLOOR)
    assert sh.consolidate_pack_batch(common) == 0
    assert sh.status(common).pack_count == sh.CONSOLIDATE_MAX_PACKS + 3


def test_deferred_tier_releases_the_claim_after_one_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import git_maintenance as gm

    repo, common = _repo(tmp_path)
    claim = common / "coordinator" / "store-hygiene.claim"
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.write_bytes(b"")
    calls = []

    def deferred(r, tier, **kw):
        calls.append(tier)
        return gm.MaintenanceResult(tier=tier, deferred="object-store lock is held")

    monkeypatch.setattr(gm, "run_tier", deferred)
    monkeypatch.setattr(sh, "_owes_maintenance", lambda r, c: True)
    monkeypatch.setattr(sh, "_box_busy", lambda: False)
    assert sh._run_daily_outcome(repo) == (0, True)
    assert calls == ["daily"]
    assert not claim.exists()
    assert not hasattr(sh, "DEFER_RETRIES") and not hasattr(sh, "DEFER_RETRY_S")


def test_ran_tier_keeps_the_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import git_maintenance as gm

    repo, common = _repo(tmp_path)
    claim = common / "coordinator" / "store-hygiene.claim"
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.write_bytes(b"")
    monkeypatch.setattr(gm, "run_tier", lambda r, t, **kw: gm.MaintenanceResult(tier=t, ran=True))
    monkeypatch.setattr(sh, "_owes_maintenance", lambda r, c: True)
    monkeypatch.setattr(sh, "_box_busy", lambda: False)
    assert sh._run_daily(repo) == 0
    assert claim.exists()


_HOLDER_CHILD = """
import sys
from pathlib import Path
from coordinator_core.git.object_store_lock import hold
with hold(Path(sys.argv[1]), wait_s=30.0, holder_label="test-holder"):
    Path(sys.argv[2]).write_text("ready")
    sys.stdin.read()
"""


def _tmp_pack_files(common, names, age_s):
    pack_dir = common / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    when = time.time() - age_s
    paths = []
    for name in names:
        p = pack_dir / name
        p.write_bytes(b"x")
        os.utime(p, (when, when))
        paths.append(p)
    return paths


_STALE_NAMES = [
    ".tmp-26264-pack-5d93aa.pack",
    ".tmp-26264-pack-5d93aa.idx",
    ".tmp-26264-pack-5d93aa.rev",
    "pack-abc.pack.tmp123",
    "pack-abc.idx.tmp123",
]


_YOUNG_S = 20 * 60
_AGED_S = sh.ORPHAN_PACK_AGE_S + 600
_TRIPLET = ["pack-aaa.pack", "pack-aaa.idx", "pack-aaa.rev"]
_UNKNOWN = ["agent-klabauter-tail", "agent-klabauter-tail", ".keepme", "pack-aaa.keep", "multi-pack-index.tmp"]


def test_sweep_removes_each_aged_orphan_class(tmp_path: Path) -> None:
    common = _common(tmp_path)
    live = _tmp_pack_files(common, _TRIPLET, 48 * 3600)
    unknown = _tmp_pack_files(common, _UNKNOWN, 48 * 3600)
    orphans = _tmp_pack_files(
        common, ["pack-bbb.rev", "pack-ccc.pack", "pack-ccc.rev", "tmp_pack_Ab12Cd", *_STALE_NAMES], _AGED_S
    )
    assert sh.sweep_orphan_pack_files(common) == len(orphans)
    assert not any(p.exists() for p in orphans)
    assert all(p.exists() for p in live + unknown)


def test_sweep_keeps_young_orphans(tmp_path: Path) -> None:
    common = _common(tmp_path)
    young = _tmp_pack_files(common, ["pack-bbb.rev", "pack-ccc.pack", *_STALE_NAMES], _YOUNG_S)
    assert sh.sweep_orphan_pack_files(common) == 0
    assert all(p.exists() for p in young)


def test_sweep_clears_a_read_only_orphan(tmp_path: Path) -> None:
    common = _common(tmp_path)
    (orphan,) = _tmp_pack_files(common, ["pack-bbb.rev"], _AGED_S)
    os.chmod(orphan, stat.S_IREAD)
    assert sh.sweep_orphan_pack_files(common) == 1
    assert not orphan.exists()


def test_sweep_on_a_missing_pack_dir_is_zero(tmp_path: Path) -> None:
    assert sh.sweep_orphan_pack_files(_common(tmp_path)) == 0


def test_sweep_reaps_an_aged_midx_lock_even_while_paused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pack_deletion_pause, "PACK_DELETION_PAUSED", True)
    common = _common(tmp_path)
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _AGED_S)
    (orphan,) = _tmp_pack_files(common, ["pack-bbb.rev"], _AGED_S)
    assert sh.sweep_orphan_pack_files(common) == 1
    assert not lock.exists()
    assert orphan.exists()


def test_sweep_keeps_a_fresh_midx_lock(tmp_path: Path) -> None:
    common = _common(tmp_path)
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _YOUNG_S)
    assert sh.sweep_orphan_pack_files(common) == 0
    assert lock.exists()


@pytest.mark.spawns_process
def test_light_daily_under_the_pause_reaps_an_aged_midx_lock_and_the_midx_write_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from coordinator_core.ops import git_maintenance as gm
    from coordinator_core.win_portability import no_console_creationflags

    def git(*args: str) -> subprocess.CompletedProcess:
        return git_setup.run(
            ["git", "-C", str(tmp_path), *args], capture_output=True, text=True, **no_console_creationflags()
        )

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", "a.txt")
    assert git("commit", "-qm", "seed").returncode == 0
    assert git("repack", "-adq").returncode == 0
    common = tmp_path / ".git"
    pack_dir = common / "objects" / "pack"
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _AGED_S)
    (orphan,) = _tmp_pack_files(common, ["pack-bbb.rev"], _AGED_S)
    assert git("multi-pack-index", "write").returncode != 0, "a dead lock must block git's own midx write"
    assert not (pack_dir / "multi-pack-index").exists()
    monkeypatch.setattr(pack_deletion_pause, "paused", lambda: True)

    result = gm.run_tier(tmp_path, "daily", heavy=False)

    assert result.rc == 0 and result.ran is True and result.deferred is None, result
    assert not lock.exists()
    assert orphan.exists()
    assert result.pack_files_reaped == 1
    status = sh.status(common)
    assert status.midx_pack_count == status.pack_count >= 1


def test_status_reports_a_stale_midx_lock_with_age_and_pack_count(tmp_path: Path) -> None:
    _, common = _repo(tmp_path, packs=3)
    assert sh.status(common).stale_midx_lock is None
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _YOUNG_S)
    assert sh.status(common).stale_midx_lock is None
    os.utime(lock, (time.time() - _AGED_S,) * 2)
    report = sh.status(common).stale_midx_lock
    assert report is not None and report["pack_count"] == 3 and report["age_s"] >= _AGED_S - 5


@pytest.mark.skipif(os.name != "nt", reason="POSIX renames an open file: age is the only evidence there")
def test_an_aged_midx_lock_held_open_survives_the_sweep_and_status_never_probes_it(tmp_path: Path) -> None:
    common = _common(tmp_path)
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _AGED_S)
    with open(lock, "rb"):
        assert sh.sweep_orphan_pack_files(common) == 0
        assert lock.exists()
        assert sh.status(common).stale_midx_lock is not None
        assert lock.exists() and not lock.with_name(lock.name + ".probe").exists()
    assert sh.sweep_orphan_pack_files(common) == 1
    assert not lock.exists()


def test_owed_by_threshold_is_true_for_an_aged_midx_lock_only(tmp_path: Path) -> None:
    _, common = _repo(tmp_path, packs=0)
    (common / "objects" / "00").mkdir()
    (lock,) = _tmp_pack_files(common, ["multi-pack-index.lock"], _YOUNG_S)
    assert sh.owed_by_threshold(common) is False
    os.utime(lock, (time.time() - _AGED_S,) * 2)
    assert sh.owed_by_threshold(common) is True


def _plant_midx(pack_dir, names) -> None:
    """A MIDX with a PNAM chunk naming `names`, in git's on-disk shape."""
    pnam = b"".join(n.encode() + b"\0" for n in names)
    pnam += b"\0" * (-len(pnam) % 4)
    table_len = 12 * 3
    header = b"MIDX" + bytes([1, 1, 2, 0]) + struct.pack(">I", len(names))
    start = len(header) + table_len
    table = b"PNAM" + struct.pack(">Q", start) + b"OIDF" + struct.pack(">Q", start + len(pnam))
    table += b"\0\0\0\0" + struct.pack(">Q", start + len(pnam) + 8)
    (pack_dir / "multi-pack-index").write_bytes(header + table + pnam + b"\0" * 8)


def test_midx_names_missing_pack_reads_the_pnam_chunk(tmp_path: Path) -> None:
    pack_dir = _store(tmp_path, packs=3)
    present = [f"pack-{i:040x}.idx" for i in range(3)]
    _plant_midx(pack_dir, present)
    assert sh.midx_names_missing_pack(tmp_path) is False
    _plant_midx(pack_dir, [*present, "pack-" + "d" * 40 + ".idx"])
    assert sh.midx_names_missing_pack(tmp_path) is True
    (pack_dir / present[0]).unlink()
    _plant_midx(pack_dir, present)
    assert sh.midx_names_missing_pack(tmp_path) is True


def test_midx_names_missing_pack_is_false_without_a_usable_midx(tmp_path: Path) -> None:
    pack_dir = _store(tmp_path, packs=2)
    assert sh.midx_names_missing_pack(tmp_path) is False
    _midx(pack_dir, 9)
    assert sh.midx_names_missing_pack(tmp_path) is False
    (pack_dir / "multi-pack-index").write_bytes(b"MIDX\x01\x01\x01\x00")
    assert sh.midx_names_missing_pack(tmp_path) is False
    assert sh.midx_names_missing_pack(tmp_path / "absent") is False


@pytest.fixture()
def no_spawn_no_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from coordinator_core.git import run
    from coordinator_core.ops.ceremony import housekeeping_liveness as hl

    def refuse(*a, **k):
        raise AssertionError("owed_by_threshold spawned or read liveness")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(run, "run_git", refuse)
    monkeypatch.setattr(hl, "liveness_status", refuse)


def test_owed_by_threshold_is_false_under_both_slacks(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=3)
    fan = common / "objects" / "00"
    fan.mkdir()
    assert sh.owed_by_threshold(common) is False


def test_owed_by_threshold_is_true_past_the_uncovered_pack_slack(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=sh.STALE_PACK_SLACK + 5)
    _midx(common / "objects" / "pack", 4)
    assert sh.owed_by_threshold(common) is True


def test_owed_by_threshold_is_true_past_the_loose_slack(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=1)
    fan = common / "objects" / "00"
    fan.mkdir()
    for i in range(sh.STALE_LOOSE_SLACK // 256 + 1):
        (fan / f"{i:038x}").write_bytes(b"x")
    assert sh.owed_by_threshold(common) is True


def test_owed_by_threshold_is_true_for_a_midx_naming_a_missing_pack(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=2)
    pack_dir = common / "objects" / "pack"
    _plant_midx(pack_dir, [f"pack-{i:040x}.idx" for i in range(2)])
    assert sh.owed_by_threshold(common) is False
    _plant_midx(pack_dir, [f"pack-{i:040x}.idx" for i in range(3)])
    assert sh.owed_by_threshold(common) is True


def test_owed_by_threshold_sees_aged_orphans_but_not_young_ones(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=1)
    young = _tmp_pack_files(common, ["pack-bbb.rev"], _YOUNG_S)
    assert sh.owed_by_threshold(common) is False
    os.utime(young[0], (time.time() - _AGED_S,) * 2)
    assert sh.owed_by_threshold(common) is True


def test_owed_by_threshold_counts_small_packs_past_the_merge_bound(tmp_path: Path, no_spawn_no_liveness) -> None:
    _, common = _repo(tmp_path, packs=sh.CONSOLIDATE_MAX_PACKS)
    assert sh.owed_by_threshold(common) is False
    pack_dir = common / "objects" / "pack"
    for i in range(sh.CONSOLIDATE_MAX_PACKS, sh.CONSOLIDATE_MAX_PACKS + 3):
        (pack_dir / f"pack-{i:040x}.idx").write_bytes(b"x")
        (pack_dir / f"pack-{i:040x}.pack").write_bytes(b"x")
    _midx(pack_dir, sh.CONSOLIDATE_MAX_PACKS + 3)
    assert sh.owed_by_threshold(common) is True


def test_owes_maintenance_is_the_threshold_or_stale_liveness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=1)
    monkeypatch.setattr(sh, "owed_by_threshold", lambda c: True)
    assert sh._owes_maintenance(repo, common) is True
    monkeypatch.setattr(sh, "owed_by_threshold", lambda c: False)
    assert sh._owes_maintenance(repo, common) is False


def test_daily_outcome_runs_the_tier_for_an_aged_orphan_on_an_otherwise_healthy_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import git_maintenance as gm

    repo, common = _repo(tmp_path, packs=1)
    _tmp_pack_files(common, ["pack-bbb.rev"], _AGED_S)
    calls = []
    monkeypatch.setattr(sh, "_box_busy", lambda: False)
    monkeypatch.setattr(gm, "run_tier", lambda r, t, **kw: calls.append(t) or gm.MaintenanceResult(tier=t, ran=True))
    assert sh._run_daily_outcome(repo) == (0, False)
    assert calls == ["daily"]


def test_daily_outcome_does_nothing_for_young_orphans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, common = _repo(tmp_path, packs=1)
    young = _tmp_pack_files(common, ["pack-bbb.rev", *_STALE_NAMES], _YOUNG_S)
    monkeypatch.setattr(sh, "_box_busy", lambda: pytest.fail("sampled load with nothing owed"))
    assert sh._run_daily_outcome(repo) == (0, False)
    assert all(p.exists() for p in young)
