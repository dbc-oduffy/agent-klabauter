"""A warm host-session snapshot reads the live rows, not the thousands of ended ones."""
import builtins
import json
import os
from pathlib import Path

from coordinator_core.session import core, host_session_registry as registry

LIVE = [f"00000000-0000-4000-8000-{n:012d}" for n in range(5)]


def _row(sid: str, cwd: Path, **extra) -> dict:
    return {"schema_version": 1, "provider": "codex", "session_id": sid, "pid": 4242,
            "start_epoch": 1700000000.0, "cwd": str(cwd), **extra}


def _populate(home: Path, ended: int) -> Path:
    folder = home / "host-sessions" / "codex"
    folder.mkdir(parents=True)
    for n in range(ended):
        sid = f"00000000-0000-4000-9000-{n:012d}"
        (folder / f"{sid}.json").write_text(json.dumps(_row(sid, home, ended_at="2026-01-01T00:00:00Z")))
    for sid in LIVE:
        (folder / f"{sid}.json").write_text(json.dumps(_row(sid, home)))
    return folder


def _count_reads(monkeypatch) -> list:
    opened: list = []
    real_open, real_read_text = builtins.open, Path.read_text
    monkeypatch.setattr(registry, "open", lambda p, *a, **k: opened.append(p) or real_open(p, *a, **k), raising=False)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: opened.append(str(self)) or real_read_text(self, *a, **k))
    return opened


def test_warm_snapshot_of_2000_ended_rows_reads_a_small_constant_number_of_files(tmp_path, monkeypatch) -> None:
    folder = _populate(tmp_path, 2000)
    monkeypatch.setattr(registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    cold = registry.snapshot()
    assert set(cold) == set(LIVE)

    opened = _count_reads(monkeypatch)
    warm = registry.snapshot()
    row_reads = [p for p in opened if str(folder) in str(p)]
    assert warm == cold
    assert len(row_reads) <= 2 * len(LIVE)


def test_a_rewritten_ended_row_is_read_again(tmp_path, monkeypatch) -> None:
    folder = _populate(tmp_path, 3)
    monkeypatch.setattr(registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    registry.snapshot()
    sid = "00000000-0000-4000-9000-000000000001"
    path = folder / f"{sid}.json"
    registry.atomic_write_bytes(path, (json.dumps(_row(sid, tmp_path)) + "\n").encode("utf-8"))
    os.utime(path, ns=(1, 1))
    assert sid in registry.snapshot()


def _settled(tmp_path: Path, monkeypatch, ended: int = 50) -> Path:
    """A populated folder whose mtime is long past, scanned once so its state is settled."""
    folder = _populate(tmp_path, ended)
    os.utime(folder, ns=(10**9, 10**9))
    monkeypatch.setattr(registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    registry._FOLDER_STATE.clear()
    registry._REJECTED.clear()
    assert set(registry.snapshot()) == set(LIVE)
    return folder


def _count_listings(monkeypatch) -> list:
    listed: list = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(str(p)) or real(p))
    return listed


def test_an_unchanged_folder_is_not_listed_and_no_ended_row_is_stat_ed(tmp_path, monkeypatch) -> None:
    folder = _settled(tmp_path, monkeypatch)
    listed, statted = _count_listings(monkeypatch), []
    real_stat = os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: statted.append(str(p)) or real_stat(p, *a, **k))
    opened = _count_reads(monkeypatch)
    assert set(registry.snapshot()) == set(LIVE)
    assert [p for p in listed if str(folder) in p] == []
    assert [p for p in statted if "9000" in p] == []
    assert [p for p in opened if "host-session-folder-state" in str(p)] == []


def test_a_cold_process_reads_the_persisted_state_once_and_lists_nothing(tmp_path, monkeypatch) -> None:
    folder = _settled(tmp_path, monkeypatch)
    registry._FOLDER_STATE.clear()
    listed, opened = _count_listings(monkeypatch), _count_reads(monkeypatch)
    assert set(registry.snapshot()) == set(LIVE)
    assert [p for p in listed if str(folder) in p] == []
    assert len([p for p in opened if "host-session-folder-state-codex" in str(p)]) == 1
    assert [p for p in opened if "9000" in str(p)] == []


def test_a_row_ended_in_place_or_gone_leaves_the_next_snapshot_without_listing(tmp_path, monkeypatch) -> None:
    folder = _settled(tmp_path, monkeypatch)
    ended_sid, gone_sid = LIVE[0], LIVE[1]
    path = folder / f"{ended_sid}.json"
    path.write_text(json.dumps(_row(ended_sid, tmp_path, ended_at=1.0)))
    (folder / f"{gone_sid}.json").unlink()
    os.utime(folder, ns=(10**9, 10**9))
    listed = _count_listings(monkeypatch)
    assert set(registry.snapshot()) == set(LIVE[2:])
    assert [p for p in listed if str(folder) in p] == []
    assert f"{ended_sid}.json" in registry._FOLDER_STATE[str(folder)].ended


def test_a_new_or_resumed_row_moves_the_folder_and_is_seen(tmp_path, monkeypatch) -> None:
    folder = _settled(tmp_path, monkeypatch)
    fresh = "00000000-0000-4000-8000-0000000000aa"
    registry.atomic_write_bytes(folder / f"{fresh}.json", json.dumps(_row(fresh, tmp_path)).encode())
    assert fresh in registry.snapshot()
    resumed = "00000000-0000-4000-9000-000000000003"
    registry.atomic_write_bytes(folder / f"{resumed}.json", json.dumps(_row(resumed, tmp_path)).encode())
    assert {fresh, resumed} <= set(registry.snapshot())
    (folder / f"{fresh}.json").unlink()
    assert fresh not in registry.snapshot()


def test_a_folder_scanned_inside_the_settle_window_is_listed_again(tmp_path, monkeypatch) -> None:
    folder = _populate(tmp_path, 3)
    monkeypatch.setattr(registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    registry._FOLDER_STATE.clear()
    registry.snapshot()
    assert not registry._FOLDER_STATE[str(folder)].settled
    listed = _count_listings(monkeypatch)
    registry.snapshot()
    assert [p for p in listed if str(folder) in p]


def test_one_snapshot_scans_once_and_hands_each_caller_its_own_copy(tmp_path, monkeypatch) -> None:
    _settled(tmp_path, monkeypatch, ended=2)
    scans = []
    real = registry._snapshot_folder
    monkeypatch.setattr(registry, "_snapshot_folder", lambda *a: scans.append(a[0]) or real(*a))
    with registry.one_snapshot():
        first = registry.snapshot()
        with registry.one_snapshot():
            second = registry.snapshot()
        first[LIVE[0]]["cwd"] = "mutated"
        third = registry.snapshot()
    assert len(scans) == len(registry.PROVIDERS)
    assert second[LIVE[0]]["cwd"] == third[LIVE[0]]["cwd"] != "mutated"
    registry.snapshot()
    assert len(scans) == 2 * len(registry.PROVIDERS)
