"""An agy launch wires one status-line writer, and a child conversation draws no coordinator line."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BIN_DIR.parents[1]
LAUNCH = BIN_DIR / "unimatrix-tui-status-launch.py"
EM_CONV = "11111111-1111-4111-8111-111111111111"
CHILD_CONV = "22222222-2222-4222-8222-222222222222"

_spec = importlib.util.spec_from_file_location("agy_coordinator_one_line", BIN_DIR / "agy-coordinator.py")
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)


def _store(root: Path, conversation: str, row: bytes) -> None:
    con = sqlite3.connect(root / f"{conversation}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (row,))
    con.commit()
    con.close()


@pytest.fixture
def conversations(tmp_path):
    _store(tmp_path, EM_CONV, b"top-level generation")
    _store(tmp_path, CHILD_CONV, b"parent_cascade_id=abc")
    return tmp_path


def _render(conversations: Path, conversation: str) -> str:
    payload = {
        "conversation_id": conversation,
        "context_window": {"remaining_percentage": 60},
        "model": {"id": "gemini-4-carbon"},
    }
    env = {**os.environ, "UNIMATRIX_AGY_CONVERSATIONS_DIR": str(conversations)}
    done = subprocess.run(
        [sys.executable, str(LAUNCH), str(REPO_ROOT), "agy"],
        input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_em_conversation_draws_the_one_coordinator_line(conversations):
    line = _render(conversations, EM_CONV)
    assert "gemini-4-carbon" in line and "\n" not in line


def test_child_conversation_draws_no_coordinator_line(conversations):
    assert _render(conversations, CHILD_CONV) == ""


def test_conversation_with_no_readable_store_still_draws_the_line(conversations):
    assert "gemini-4-carbon" in _render(conversations, "33333333-3333-4333-8333-333333333333")


def test_interactive_launch_wires_no_second_writer(monkeypatch):
    seen = []
    monkeypatch.syspath_prepend(str(BIN_DIR))
    from _unimatrix import pty_bar

    monkeypatch.setattr(pty_bar, "run_with_bar", lambda *a, **k: seen.append("bar") or 0)
    monkeypatch.setattr(ac, "agy_binary", lambda: "agy")
    monkeypatch.setattr(ac, "exec_agy", lambda argv: seen.append(argv) or 0)
    monkeypatch.setattr(ac.os, "name", "posix")

    assert ac.main(["--add-dir", "/repo"]) == 0
    assert len(seen) == 1 and seen[0][0] == "agy"
    assert not hasattr(ac, "run_interactive")
    assert "pty_bar" not in (BIN_DIR / "agy-coordinator.py").read_text(encoding="utf-8")
