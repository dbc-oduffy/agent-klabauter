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
    path.write_text(json.dumps(_row(sid, tmp_path)) + "\n")
    os.utime(path, ns=(1, 1))
    assert sid in registry.snapshot()
