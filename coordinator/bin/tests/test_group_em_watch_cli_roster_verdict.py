"""group-em-watch-cli takes its seat verdict from the Unimatrix roster, not the box-local heartbeat."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _mirror(name: str, far: str, box: str, sid: str) -> dict:
    return {"name": name, "unimatrixFarName": far, "sessionId": sid, "unimatrixRemote": f"me@{box}-lan",
            "unimatrixBox": box, "unimatrixFarSeen": int(time.time() * 1000), "pid": os.getpid()}


def _run(tmp_path: Path, rows: list):
    config = tmp_path / "config"
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    for i, row in enumerate(rows):
        (sessions / f"{i}.json").write_text(json.dumps(row), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(config), "COORDINATOR_SETTINGS_HOME": str(home)}
    root = tmp_path / "repo"
    root.mkdir()
    return subprocess.run(
        [sys.executable, str(BIN / "group-em-watch-cli.py"), "--repo-root", str(root)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120, creationflags=NO_CONSOLE,
    )


def _first(proc) -> str:
    assert "Traceback" not in proc.stderr, proc.stderr
    return proc.stdout.splitlines()[0]


def test_remote_holder_reads_held_by_name_on_box(tmp_path):
    rows = [_mirror("group-em-31.machine-a", "group-em-31", "machine-a", "11111111-1111-4111-8111-111111111111")]
    assert _first(_run(tmp_path, rows)) == "GROUP EM WATCH: held by group-em-31 on machine-a"


def test_two_remote_holders_are_all_named(tmp_path):
    rows = [_mirror("group-em-31.machine-a", "group-em-31", "machine-a", "11111111-1111-4111-8111-111111111111"),
            _mirror("group-em-4a.mini", "group-em-4a", "mini", "22222222-2222-4222-8222-222222222222")]
    line = _first(_run(tmp_path, rows))
    assert line.startswith("GROUP EM WATCH: ambiguous")
    assert "group-em-31 on machine-a" in line and "group-em-4a on mini" in line


def test_no_holder_on_any_box_is_vacant_or_unknown_never_held(tmp_path):
    line = _first(_run(tmp_path, []))
    assert line.startswith(("GROUP EM WATCH: vacant", "GROUP EM WATCH: unknown")), line
    assert "held by" not in line
