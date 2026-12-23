from __future__ import annotations

import json
from datetime import datetime

from coordinator_core.hooks.support.friction_log import record_friction


def _rows(root):
    path = root / ".coordinator-local" / "hook-friction.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_row_shape_lands_at_repo_root(tmp_path):
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)

    record_friction("some-check.py", "wait — no", "Stop", str(sub))
    record_friction("other.py", "second", "Stop", str(sub))

    first, second = _rows(tmp_path)
    assert list(first) == ["ts", "guard_id", "event", "deny_text", "cwd"]
    assert first["guard_id"] == "some-check.py"
    assert first["event"] == "Stop"
    assert first["deny_text"] == "wait — no"
    assert first["cwd"] == str(sub)
    ts = datetime.fromisoformat(first["ts"])
    assert ts.utcoffset().total_seconds() == 0 and ts.microsecond == 0
    assert second["guard_id"] == "other.py"
    raw = (tmp_path / ".coordinator-local" / "hook-friction.jsonl").read_text(encoding="utf-8")
    assert "—" in raw


def test_no_repo_uses_cwd(tmp_path, monkeypatch):
    from coordinator_core.hooks.support import friction_log

    monkeypatch.setattr(friction_log, "show_toplevel", lambda cwd: None)
    record_friction("g", "t", "Stop", str(tmp_path))
    assert _rows(tmp_path)[0]["cwd"] == str(tmp_path)


def test_empty_cwd_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record_friction("g", "t", "Stop", "")
    record_friction("g", "t", "Stop", None)
    assert list(tmp_path.iterdir()) == []


def test_never_raises(tmp_path):
    blocker = tmp_path / ".coordinator-local"
    blocker.write_text("a file where the directory goes", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    record_friction("g", "t", "Stop", str(tmp_path))
    assert blocker.is_file()
