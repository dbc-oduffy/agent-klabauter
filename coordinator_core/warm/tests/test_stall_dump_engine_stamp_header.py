"""Every stall dump, full record or stub, carries the running engine's stamp and source sha."""

from __future__ import annotations

import os
from pathlib import Path

from coordinator_core.warm import breadcrumb, hang_restart, server, skew
import pytest


def _publish(root: Path, identity: str) -> None:
    skew.write_engine_stamp(root, identity)
    (root / "coordinator_core" / skew.ENGINE_SOURCE_HEAD_FILENAME).write_text(identity + "\n", encoding="utf-8")


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_full_and_stub_dumps_carry_stamp_and_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall_dir = tmp_path / "svc" / "stall-dumps"
    monkeypatch.setattr(hang_restart, "maybe_restart", lambda *a, **k: None)
    monkeypatch.setattr(server, "_read_engine_stamp_lines", lambda: "engine-stamp: sha:abc123\nsource-sha: abc123\n")
    full = server._write_stall_record(stall_dir, None, key="a", leg="{}")
    stub = server._write_stall_record(stall_dir, None, key="b", leg="{}")
    assert full != stub
    assert _lines(full)[:2] == ["engine-stamp: sha:abc123", "source-sha: abc123"]
    assert "--- threads ---" in full.read_text(encoding="utf-8")
    stub_lines = _lines(stub)
    assert stub_lines[0].startswith("stub:")
    assert stub_lines[1:3] == ["engine-stamp: sha:abc123", "source-sha: abc123"]


def test_stall_class_still_leads_the_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall_dir = tmp_path / "svc" / "stall-dumps"
    monkeypatch.setattr(hang_restart, "maybe_restart", lambda *a, **k: None)
    monkeypatch.setattr(server, "_read_engine_stamp_lines", lambda: "engine-stamp: s\nsource-sha: x\n")
    full = server._write_stall_record(stall_dir, None, key="a", stall_class="io-wait")
    assert _lines(full)[:3] == ["stall-class: io-wait", "engine-stamp: s", "source-sha: x"]


def test_reads_stamp_and_strips_dirty_suffix_from_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(tmp_path, "sha:deadbeef+dirty-1234")
    monkeypatch.setattr(server, "_engine_clone_root", lambda: Path(tmp_path))
    assert server._read_engine_stamp_lines() == (
        "engine-stamp: sha:deadbeef+dirty-1234\nsource-sha: deadbeef\n"
    )


def test_unstamped_tree_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_engine_clone_root", lambda: Path(tmp_path))
    assert server._read_engine_stamp_lines() == "engine-stamp: unstamped\nsource-sha: unknown\n"


def _crumb(root: Path, pid: int, sha: str) -> None:
    breadcrumb.write_breadcrumb(pipe="p", pid=pid, stable_pid_start_epoch=1, engine_sha=sha, engine_root=root)


def test_own_breadcrumb_sha_outranks_stale_published_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(tmp_path, "sha:7cb084f0")
    _crumb(tmp_path, os.getpid(), "391997f478")
    monkeypatch.setattr(server, "_engine_clone_root", lambda: Path(tmp_path))
    assert server._read_engine_stamp_lines().endswith("source-sha: 391997f478\n")


def test_breadcrumb_read_at_dump_time_not_baked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_engine_clone_root", lambda: Path(tmp_path))
    _crumb(tmp_path, os.getpid(), "aaaa1111")
    assert "source-sha: aaaa1111\n" in server._read_engine_stamp_lines()
    _crumb(tmp_path, os.getpid(), "bbbb2222")
    assert "source-sha: bbbb2222\n" in server._read_engine_stamp_lines()


def test_foreign_breadcrumb_is_not_this_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(tmp_path, "sha:deadbeef")
    _crumb(tmp_path, os.getpid() + 1, "391997f478")
    monkeypatch.setattr(server, "_engine_clone_root", lambda: Path(tmp_path))
    assert server._read_engine_stamp_lines().endswith("source-sha: deadbeef\n")
