"""The "halted again after the engine resumed it once" notice carries both dates and never goes out for a halt from
before this box switched automatic resume on.

Spec backlink: coordinator_core/ops/dispatch_emit/unlanded_ask.py (_report_silent_refire)
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask as ua

RUN = "warp-2026-12-13-x-20261213T100000-abcdef"


def _at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


RESUMED, HALTED = _at("2026-12-13T10:05"), _at("2026-12-21T09:30")


@pytest.mark.parametrize("since, told", [
    ("2026-12-25T06:54", False),
    ("2026-12-20T00:00", True),
    (None, True),
])
def test_only_a_halt_after_the_switch_on_is_told_and_with_its_dates(monkeypatch, tmp_path: Path, since, told) -> None:
    lines: list = []
    monkeypatch.setattr(ua, "_launched_and_halted_again", lambda *a: True)
    monkeypatch.setattr(ua, "_enqueue_notice", lambda repo, key, stem, run, cause, kind, line, summary: lines.append(line))
    monkeypatch.setattr(ua.auto_resume_gate, "since", lambda: _at(since) if since else None)
    sstate = {"published": [RUN, "x"], "last_refire_at": RESUMED}
    ua._report_silent_refire(SimpleNamespace(root=tmp_path), "x", RUN, sstate, {"hat": HALTED}, _at("2026-12-25T07:00"))
    assert len(lines) == told
    if told:
        assert "halted again on 2026-12-21 09:30Z" in lines[0] and "resumed it once on 2026-12-13 10:05Z" in lines[0]
