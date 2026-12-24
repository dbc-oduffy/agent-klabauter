"""Ended host-session rows older than 14 days move to host-sessions/ended/; live rows never move."""
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.session import core, external_registry, host_session_registry as registry

DAY = 86400.0
OLD = f"00000000-0000-4000-9000-{1:012d}"
OLD2 = f"00000000-0000-4000-9000-{2:012d}"
RECENT = f"00000000-0000-4000-9000-{3:012d}"
DEAD = f"00000000-0000-4000-9000-{4:012d}"
BAD = f"00000000-0000-4000-9000-{5:012d}"
STRSTAMP = f"00000000-0000-4000-9000-{6:012d}"
LIVE = "00000000-0000-4000-8000-000000000001"
ENDER = "00000000-0000-4000-8000-000000000002"


def _row(sid: str, cwd: Path, **extra) -> dict:
    return {"schema_version": 1, "provider": "codex", "session_id": sid, "pid": 4242,
            "start_epoch": 1700000000.0, "cwd": str(cwd), **extra}


def _put(folder: Path, sid: str, row: dict | str, age_days: float = 0.0) -> Path:
    path = folder / f"{sid}.json"
    registry.atomic_write_bytes(path, (row if isinstance(row, str) else json.dumps(row) + "\n").encode("utf-8"))
    when = int((time.time() - age_days * DAY) * 1e9)
    os.utime(path, ns=(when, when))
    return path


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(external_registry, "settings_home", lambda: tmp_path)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid != 999)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    registry._FOLDER_STATE.clear()
    registry._REJECTED.clear()
    return tmp_path


def _folder(home: Path) -> Path:
    folder = home / "host-sessions" / "codex"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _fleet(home: Path) -> Path:
    folder = _folder(home)
    old = time.time() - 20 * DAY
    _put(folder, OLD, _row(OLD, home, ended_at=old, name="repo-codex-box-7", address_version=1, box="box"), 20)
    _put(folder, OLD2, _row(OLD2, home, ended_at=old), 20)
    _put(folder, RECENT, _row(RECENT, home, ended_at=time.time() - DAY), 1)
    _put(folder, DEAD, _row(DEAD, home, pid=999), 20)
    _put(folder, BAD, "{not json", 20)
    _put(folder, STRSTAMP, _row(STRSTAMP, home, ended_at="2026-01-01T00:00:00Z"), 20)
    _put(folder, LIVE, _row(LIVE, home), 20)
    _put(folder, ENDER, _row(ENDER, home), 0)
    assert set(registry.snapshot()) == {LIVE, ENDER}
    return folder


def _archived(home: Path) -> set:
    archive = home / "host-sessions" / "ended"
    return {p.stem for p in archive.glob("*.json")} if archive.is_dir() else set()


def test_only_long_ended_rows_move_and_every_other_row_stays(home) -> None:
    folder = _fleet(home)
    registry.unregister(ENDER)
    assert _archived(home) == {OLD, OLD2}
    assert {p.stem for p in folder.glob("*.json")} == {RECENT, DEAD, BAD, STRSTAMP, LIVE, ENDER}
    assert not (folder / f"{OLD}.json").exists()
    assert (home / "host-sessions" / "ended" / f"{OLD}.json").read_text().count("ended_at") == 1
    assert set(registry.snapshot()) == {LIVE}


def test_a_session_end_with_an_explicit_directory_archives_nothing(home) -> None:
    folder = _fleet(home)
    registry.unregister(ENDER, folder)
    assert _archived(home) == set()


def test_a_batch_is_capped(home, monkeypatch) -> None:
    folder = _folder(home)
    old = time.time() - 20 * DAY
    for n in range(10, 20):
        sid = f"00000000-0000-4000-9000-{n:012d}"
        _put(folder, sid, _row(sid, home, ended_at=old), 20)
    _put(folder, ENDER, _row(ENDER, home))
    registry.snapshot()
    monkeypatch.setattr(registry, "_ARCHIVE_BATCH", 4)
    registry.unregister(ENDER)
    assert len(_archived(home)) == 4


def test_live_rows_survive_any_sequence_of_session_ends(home) -> None:
    folder = _fleet(home)
    for sid in (ENDER, ENDER, LIVE, ENDER):
        registry.snapshot()
        registry.unregister(sid)
    un_ended = {sid for sid in (DEAD, BAD)}
    assert un_ended <= {p.stem for p in folder.glob("*.json")}


def test_a_row_resumed_between_candidate_choice_and_lock_is_not_moved(home) -> None:
    folder = _fleet(home)
    _put(folder, OLD, _row(OLD, home), 20)
    registry.unregister(ENDER)
    assert OLD not in _archived(home)
    assert (folder / f"{OLD}.json").exists()


def test_a_row_whose_archive_copy_exists_is_unlinked_and_a_resumed_one_is_kept(home) -> None:
    folder = _fleet(home)
    archive = home / "host-sessions" / "ended"
    archive.mkdir(parents=True)
    (archive / f"{OLD}.json").write_text("archived\n")
    _put(folder, OLD2, _row(OLD2, home), 20)
    registry.unregister(ENDER)
    assert not (folder / f"{OLD}.json").exists()
    assert (archive / f"{OLD}.json").read_text() == "archived\n"
    assert (folder / f"{OLD2}.json").exists()
    assert OLD2 not in _archived(home)


def test_a_peers_json_target_is_not_moved(home) -> None:
    folder = _fleet(home)
    peers = home / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text(json.dumps({"peers": [{"name": "p", "vendor": "codex", "target": OLD}]}))
    registry.unregister(ENDER)
    assert _archived(home) == {OLD2}
    assert (folder / f"{OLD}.json").exists()


def test_nothing_moves_when_peers_json_is_unreadable(home) -> None:
    _fleet(home)
    peers = home / "unimatrix" / "peers.json"
    peers.parent.mkdir()
    peers.write_text("{broken")
    registry.unregister(ENDER)
    assert _archived(home) == set()


def test_is_ended_is_true_before_during_and_after_the_move(home, monkeypatch) -> None:
    _fleet(home)
    written, release = threading.Event(), threading.Event()
    real = registry.atomic_write_bytes

    def paused(path, data, **kwargs) -> None:
        real(path, data, **kwargs)
        if Path(path).parent.name == "ended":
            written.set()
            assert release.wait(5)

    monkeypatch.setattr(registry, "atomic_write_bytes", paused)
    worker = threading.Thread(target=registry.unregister, args=(ENDER,))
    worker.start()
    try:
        assert written.wait(5)
        seen = []
        other = threading.Thread(target=lambda: seen.append(registry.is_ended(OLD)))
        other.start()
        other.join(5)
        assert seen == [True]
    finally:
        release.set()
        worker.join(5)
    assert OLD in _archived(home)
    assert registry.is_ended(OLD) is True
    assert external_registry.is_ended(OLD) is True


def test_is_ended_survives_a_move_between_its_folder_check_and_its_archive_check(home, monkeypatch) -> None:
    folder = _fleet(home)
    real_read = registry._read_row_text

    def moving(path, **kwargs):
        monkeypatch.setattr(registry, "_read_row_text", real_read)
        assert registry._archive_row(folder, f"{OLD}.json", time.time() - 14 * DAY)
        return real_read(path, **kwargs)

    monkeypatch.setattr(registry, "_read_row_text", moving)
    assert registry.is_ended(OLD) is True


def test_host_gone_is_false_for_an_ended_sid_before_and_after_the_move(home) -> None:
    _fleet(home)
    assert registry.host_gone(OLD) is False
    registry.unregister(ENDER)
    assert OLD in _archived(home)
    assert registry.host_gone(OLD) is False


def _resume_env(monkeypatch, home: Path):
    import psutil

    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "unknown")
    host = SimpleNamespace(pid=123, name=lambda: "codex.exe", create_time=lambda: 456,
                           cmdline=lambda: ["codex", "app-server"])
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(parents=lambda: [host]))
    return host


@pytest.mark.parametrize("module", [registry, external_registry])
def test_resuming_an_archived_session_keeps_its_name_box_and_parent(home, monkeypatch, module) -> None:
    folder = _folder(home)
    parent = "00000000-0000-4000-8000-0000000000f0"
    _put(folder, OLD, _row(OLD, home, ended_at=time.time() - 20 * DAY, parent_session_id=parent), 20)
    _put(folder, OLD2, _row(OLD2, home, ended_at=time.time() - 20 * DAY, name="repo-codex-box-7",
                            address_version=1, box="box"), 20)
    _put(folder, ENDER, _row(ENDER, home))
    registry.snapshot()
    registry.unregister(ENDER)
    assert {OLD, OLD2} <= _archived(home) and registry.is_ended(OLD)
    _resume_env(monkeypatch, home)
    payload = {"hook_event_name": "SessionStart", "source": "resume", "cwd": str(home)}
    named = module.register_current({**payload, "session_id": OLD2})
    assert (named["name"], named["box"]) == ("repo-codex-box-7", "box")
    record = module.register_current({**payload, "session_id": OLD})
    assert record["parent_session_id"] == parent
    assert "ended_at" not in record
    assert registry.is_ended(OLD) is False
    assert external_registry.is_ended(OLD) is False
    assert OLD not in _archived(home)
    assert (folder / f"{OLD}.json").exists()


def test_an_archived_alias_is_not_reissued(home, monkeypatch) -> None:
    folder = _fleet(home)
    registry.unregister(ENDER)
    assert OLD in _archived(home)
    for path in folder.glob("*.json"):
        path.unlink()
    draws = iter(["7", "zzz"])
    monkeypatch.setattr(registry, "_draw_codex_suffix", lambda: next(draws))
    monkeypatch.setattr(registry.socket, "gethostname", lambda: "box")
    issued = registry._allocate_address(folder, str(home / "repo"))
    assert issued["name"] == "repo-codex-box-zzz"


def test_land_run_spawn_parent_reads_the_archived_row(home) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    folder = _folder(home)
    parent = "00000000-0000-4000-8000-0000000000f0"
    _put(folder, OLD, _row(OLD, home, ended_at=time.time() - 20 * DAY, parent_session_id=parent), 20)
    _put(folder, ENDER, _row(ENDER, home))
    registry.snapshot()
    assert land_run._spawn_parent(OLD) == parent
    registry.unregister(ENDER)
    assert OLD in _archived(home)
    assert land_run._spawn_parent(OLD) == parent
