"""`unimatrix-send.py --status <id>` tells a Codex id's stages apart from codex-outcomes.jsonl rows alone."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status as ms  # noqa: E402
from _unimatrix import observed_state  # noqa: E402

MSG = "33c746845f22"
AGED = "inflight-aged-undelivered"
LATE = "queued-late-after-timeout"


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _journal(home, rows):
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"peer": "p", "msg_id": MSG, **row}) + "\n" for row in rows))


def _status(home, msg_id=MSG):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_each_codex_stage_reads_differently_and_never_unknown(home):
    lines = {}
    for name, rows in {
        "enqueued": [{"at": 1, "event": "enqueued"}],
        "held": [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "held"}],
        "aged": [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "held", "outcome": AGED}],
        "echoed": [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "injected"}],
        "late": [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "held", "outcome": AGED},
                 {"at": 3, "event": "injected", "outcome": LATE}],
    }.items():
        _journal(home, rows)
        lines[name] = _status(home)
        assert not lines[name].startswith("unknown"), lines[name]
        assert "[codex; evidence" in lines[name]
        assert lines[name].startswith("queued, not seen (no receiver receipt for this family): ")
    assert len(set(lines.values())) == 5
    assert "no echo yet" in lines["enqueued"] and "app-server queue" in lines["enqueued"]
    assert "behind an earlier Codex item" in lines["held"]
    assert "not a failure" in lines["aged"] and "not handed" not in lines["aged"]
    assert "echoed into the Codex session at the leg's turn" in lines["echoed"]
    assert "after the router's age bound" in lines["late"] and "codex-outcomes.jsonl (injected)" in lines["late"]


def test_stage_follows_the_latest_row_queued_to_pending_aged_to_echoed(home):
    _journal(home, [{"at": 1, "event": "enqueued"}])
    first = ms.describe(ms.lookup(MSG, home))
    _journal(home, [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "held", "outcome": AGED}])
    aged = ms.describe(ms.lookup(MSG, home))
    _journal(home, [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "held", "outcome": AGED},
                    {"at": 3, "event": "injected", "outcome": LATE}])
    late = ms.lookup(MSG, home)
    assert "no echo yet" in first and "pending past" in aged
    assert late["state"] == "queued" and ms.codex_stage(late["detail"]) == "late"
    assert len({first, aged, ms.describe(late)}) == 3


@pytest.mark.parametrize("row", [
    {"event": "enqueued"}, {"event": "held"}, {"event": "held", "outcome": AGED},
])
def test_waiting_stages_say_waiting_for_the_peers_next_turn_and_never_lost(home, row):
    _journal(home, [{"at": 1, **row}])
    words = ms.describe(ms.lookup(MSG, home))
    assert ": waiting for p's next turn" in words and "lost" not in words


def test_only_failed_and_expired_rows_say_lost(home):
    _journal(home, [{"at": 1, "event": "failed"}])
    assert "lost" in ms.describe(ms.lookup(MSG, home))
    _journal(home, [{"at": 1, "event": "failed", "outcome": ms.HELD_EXPIRED_RESTART}])
    assert "text was lost" in ms.describe(ms.lookup(MSG, home))


def test_a_harvested_row_is_replied_and_a_failed_row_is_not_handed(home):
    _journal(home, [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "injected"}, {"at": 3, "event": "harvested"}])
    assert ms.describe(ms.lookup(MSG, home)) == "replied"
    _journal(home, [{"at": 2, "event": "failed"}])
    words = ms.describe(ms.lookup(MSG, home))
    assert words.startswith("not handed: lost")
    _journal(home, [{"at": 2, "event": "injected"}, {"at": 3, "event": "harvested", "forwarded": False}])
    words = ms.describe(ms.lookup(MSG, home))
    assert "replied" not in words and "was not forwarded to you" in words


def test_read_is_claimed_only_from_a_seen_row_never_a_codex_event(home):
    _journal(home, [{"at": 1, "event": "enqueued"}, {"at": 2, "event": "injected"}])
    assert ms.lookup(MSG, home)["state"] == "queued"
    assert observed_state.write_seen(MSG, "codex", "sess", home)
    seen = ms.lookup(MSG, home)
    assert seen["state"] == "seen" and ms.codex_stage(seen["detail"]) is None
    assert ms.describe(seen) == "seen at hook"
    assert "seen at hook" in _status(home)


def test_codex_stage_is_none_for_a_row_without_a_codex_event():
    assert ms.codex_stage({"family": "codex", "session": "s"}) is None
    assert ms.codex_stage(None) is None
    assert ms.codex_stage({"event": "harvested"}) is None
    assert set(ms.CODEX_EVENT_STATE.values()) <= set(observed_state.STATES)


def test_an_id_with_no_codex_row_is_still_unknown(home):
    assert _status(home, "ffffffffffff").startswith("unknown")
