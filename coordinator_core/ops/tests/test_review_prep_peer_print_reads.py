"""review.prep reads each peer's print files once per change: a stat-keyed cache serves unchanged prints, and the ledger is skipped when declarations and records already name every path."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep
from coordinator_core.ops.dispatch_emit import own_hunk_candidate, run_write_prints as rwp
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir


def _age(path: Path, seconds: float = 60.0) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def _counting_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reads: list[str] = []
    real = Path.read_bytes

    def counted(self: Path) -> bytes:
        reads.append(str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", counted)
    return reads


def _write_log(root: Path, run: str, lines: list[dict]) -> Path:
    path = record_dir(root, run) / rwp.PRINT_LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8")
    return path


def test_unchanged_print_log_is_read_once_across_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = _write_log(tmp_path, "peerA", [{"path": "a.py", "sha": "1" * 40, "at": 1.0}])
    _age(log)
    reads = _counting_reads(monkeypatch)
    first = rwp._read_log(tmp_path, "peerA")
    second = rwp._read_log(tmp_path, "peerA")
    assert first == second == [{"path": "a.py", "sha": "1" * 40, "at": 1.0, "window_start": None, "dropped": False}]
    assert reads.count(str(log)) == 1


def test_a_changed_print_log_is_reread(tmp_path: Path) -> None:
    log = _write_log(tmp_path, "peerA", [{"path": "a.py", "sha": "1" * 40}])
    _age(log)
    assert [e["path"] for e in rwp._read_log(tmp_path, "peerA")] == ["a.py"]
    log.write_text(log.read_text(encoding="utf-8") + json.dumps({"path": "b.py", "sha": "2" * 40}) + "\n", encoding="utf-8")
    _age(log, 30.0)
    assert [e["path"] for e in rwp._read_log(tmp_path, "peerA")] == ["a.py", "b.py"]


def test_a_same_size_rewrite_inside_the_settle_window_is_never_served_stale(tmp_path: Path) -> None:
    log = _write_log(tmp_path, "peerA", [{"path": "a.py", "sha": "1" * 40}])
    assert [e["sha"] for e in rwp._read_log(tmp_path, "peerA")] == ["1" * 40]
    log.write_text(json.dumps({"path": "a.py", "sha": "2" * 40}) + "\n", encoding="utf-8")
    os.utime(log, ns=(log.stat().st_atime_ns, log.stat().st_mtime_ns))
    assert [e["sha"] for e in rwp._read_log(tmp_path, "peerA")] == ["2" * 40]


def test_printed_blobs_is_cached_by_stat_and_reflects_a_rewrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rdir = record_dir(tmp_path, "peerB")
    rdir.mkdir(parents=True)
    prints = rdir / rwp.PRINTS_FILE
    prints.write_text(json.dumps({"x.py": "a" * 40, "gone.py": ""}), encoding="utf-8")
    _age(prints)
    reads = _counting_reads(monkeypatch)
    assert own_hunk_candidate.printed_blobs(rdir) == {"x.py": "a" * 40}
    assert own_hunk_candidate.printed_blobs(rdir) == {"x.py": "a" * 40}
    assert reads.count(str(prints)) == 1
    prints.write_text(json.dumps({"y.py": "b" * 40, "x.py": "a" * 40}), encoding="utf-8")
    _age(prints, 30.0)
    assert own_hunk_candidate.printed_blobs(rdir) == {"y.py": "b" * 40, "x.py": "a" * 40}


def test_missing_or_malformed_prints_are_empty(tmp_path: Path) -> None:
    rdir = record_dir(tmp_path, "peerC")
    assert own_hunk_candidate.printed_blobs(rdir) == {}
    rdir.mkdir(parents=True)
    (rdir / rwp.PRINTS_FILE).write_text("[1, 2", encoding="utf-8")
    assert own_hunk_candidate.printed_blobs(rdir) == {}


def _peer(root: Path, run: str, declared: list[str]) -> None:
    rdir = root / RECORD_DIR_ROOT / run
    rdir.mkdir(parents=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": declared}), encoding="utf-8")


def test_peer_evidence_skips_the_ledger_when_every_path_is_declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _peer(tmp_path, "peerD", ["a.py", "b.py"])
    seen: list[str] = []
    monkeypatch.setattr(rwp, "print_log", lambda root, run: seen.append(run) or [])
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.run_token.is_live", lambda root, run: True)
    assert review_prep._peer_evidence(tmp_path, "me", ["a.py", "b.py"]) == {"a.py": ("peerD",), "b.py": ("peerD",)}
    assert seen == []


def test_peer_evidence_still_reads_the_ledger_for_an_undeclared_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _peer(tmp_path, "peerE", ["a.py"])
    seen: list[str] = []
    monkeypatch.setattr(rwp, "print_log", lambda root, run: seen.append(run) or [{"path": "z.py", "dropped": False}])
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.run_token.is_live", lambda root, run: True)
    found = review_prep._peer_evidence(tmp_path, "me", ["a.py", "z.py"])
    assert seen == ["peerE"]
    assert found == {"a.py": ("peerE",), "z.py": ()}


def test_the_stat_cache_never_grows_past_its_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rwp, "_STAT_CACHE", {})
    monkeypatch.setattr(rwp, "_STAT_CACHE_MAX", 2)
    for i in range(5):
        f = tmp_path / f"f{i}.json"
        f.write_text("{}", encoding="utf-8")
        _age(f)
        rwp.stat_cached(f, lambda raw: raw)
    assert len(rwp._STAT_CACHE) <= 2
