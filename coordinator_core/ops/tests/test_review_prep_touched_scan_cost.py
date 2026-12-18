"""run_touched_paths stats only sinks that exist and decodes only lines at or after the cutoff."""

from __future__ import annotations

import json
import os

from coordinator_core.ops import review_prep
from coordinator_core.ops.dispatch_emit import land_run, measured_rev
from coordinator_core.session import core, touch_record

SINK = touch_record.RECORD_FILENAME


def _line(ts: float, path: str, verb: str = touch_record.VERB_TOUCH) -> bytes:
    return (json.dumps({"v": 1, "verb": verb, "ts": ts, "sid": "s1", "agent": None, "path": path}, separators=(",", ":")) + "\n").encode()


def test_line_ts_before_skips_only_lines_with_a_readable_earlier_ts():
    assert review_prep._line_ts_before(_line(10.5, "a"), 20.0)
    assert not review_prep._line_ts_before(_line(30.0, "a"), 20.0)
    assert not review_prep._line_ts_before(b'{"verb":"touch","path":"a"}\n', 20.0)
    assert not review_prep._line_ts_before(b'{"v":1,"ts":"x","path":"a"}\n', 20.0)
    assert not review_prep._line_ts_before(b'{"v":1,"ts":5}', 20.0)


def test_run_touched_paths_stats_no_sink_for_an_agent_with_no_dir(tmp_path, monkeypatch):
    hub = tmp_path / "sessions"
    (hub / "s1").mkdir(parents=True)
    (hub / ".agents" / "live").mkdir(parents=True)
    rows = ["live\tx\ty\t1"] + [f"gone{i}\tx\ty\t1" for i in range(50)]
    (hub / "s1" / "dispatched-agents.txt").write_text("\n".join(rows), encoding="utf-8")
    (hub / "s1" / SINK).write_bytes(_line(100.0, "old.py") + _line(5000.0, "new.py") + _line(5001.0, "read.py", touch_record.VERB_RELEASE))
    (hub / ".agents" / "live" / SINK).write_bytes(_line(5002.0, "agent.py"))
    monkeypatch.setattr(core, "sessions_dir", lambda _root: str(hub))
    monkeypatch.setattr(land_run, "_firing_sessions", lambda *a, **k: {"s1"})
    monkeypatch.setattr(land_run, "_prior_pass_sessions", lambda *a, **k: set())
    monkeypatch.setattr(measured_rev, "touched_paths", lambda *a, **k: [])
    statted = []
    real_stat = os.stat

    def counting(path, *a, **k):
        if str(path).endswith(SINK):
            statted.append(str(path))
        return real_stat(path, *a, **k)

    monkeypatch.setattr(os, "stat", counting)
    out = review_prep.run_touched_paths(tmp_path, "run-x", "", int(4000 * 1e9))
    assert out == ["agent.py", "new.py"]
    assert len(statted) == 2, statted
