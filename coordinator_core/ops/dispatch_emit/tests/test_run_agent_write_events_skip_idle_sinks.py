"""An agent whose touch record was last appended before the run started is never opened."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import terminal_commit_review as tcr
from coordinator_core.session import core, touch_record

SID = "sess-a"
PATH = "pkg/a.py"


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hub = tmp_path / "hub"
    (hub / SID).mkdir(parents=True)
    monkeypatch.setattr(core, "sessions_dir", lambda *_a, **_k: str(hub))
    return hub


def _agent(hub: Path, root: Path, name: str, *, mtime: float | None = None) -> Path:
    agent_dir = hub / ".agents" / name
    agent_dir.mkdir(parents=True)
    (agent_dir / "em-session-id.txt").write_text(SID + "\n", encoding="utf-8")
    sink = touch_record.sink_path(agent_dir)
    touch_record.append_event(
        sink, session_id=SID, agent_id=name, verb="T", path=PATH, content_hash="h-" + name, kind="w",
    )
    if mtime is not None:
        os.utime(sink, (mtime, mtime))
    with (hub / SID / "dispatched-agents.txt").open("a", encoding="utf-8") as fh:
        fh.write(f"{name}\texecutor\n")
    return Path(sink)


def _opened(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    real = tcr._agent_newest_hashed_writes
    monkeypatch.setattr(
        tcr, "_agent_newest_hashed_writes", lambda hub, agent, paths: seen.append(agent) or real(hub, agent, paths)
    )
    return seen


def test_only_the_agent_that_wrote_since_the_start_is_opened(tmp_path, hub, monkeypatch):
    now = time.time()
    for i in range(20):
        _agent(hub, tmp_path, f"idle{i}", mtime=now - 3600)
    _agent(hub, tmp_path, "live")
    seen = _opened(monkeypatch)

    out = tcr._run_agent_write_events(tmp_path, SID, now - 60, [PATH])

    assert seen == ["live"]
    assert out[PATH][0] == "h-live"


def test_a_sink_touched_within_the_clock_slack_is_still_read(tmp_path, hub, monkeypatch):
    now = time.time()
    _agent(hub, tmp_path, "edge", mtime=now - 1)
    seen = _opened(monkeypatch)

    tcr._run_agent_write_events(tmp_path, SID, now, [PATH])

    assert seen == ["edge"]


def test_an_absent_live_sink_is_not_taken_for_idle(tmp_path):
    assert tcr._sink_idle_since(tmp_path / "missing", time.time()) is False
