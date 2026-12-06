"""Behavior pins for message_status.lookup: one test per route and per DoE acceptance rule."""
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
from _unimatrix.adapters.vibe import drain, spool_append  # noqa: E402

SID = "1f0e6d2e-8a41-4c66-9b2e-000000000004"
DIGEST = "d" * 64


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _deliveries(home, rows):
    _write(ms.deliveries_path(home), rows)


def _codex(home, rows):
    _write(ms.codex_outcomes_path(home), rows)


def test_codex_outcomes_path_is_under_the_settings_home(home):
    assert ms.codex_outcomes_path() == home / "unimatrix" / "codex-outcomes.jsonl"
    assert ms.codex_outcomes_path(home / "x") == home / "x" / "unimatrix" / "codex-outcomes.jsonl"


def test_vibe_queued_is_enqueued_and_drained_is_consumed(home):
    mid = spool_append(SID, "hello", settings_home=home)["msg_id"]
    queued = ms.lookup(mid)
    assert (queued["state"], queued["route"]) == ("enqueued", "vibe")
    assert "queue.jsonl" in queued["evidence"]
    drain(SID, home)
    drained = ms.lookup(mid)
    assert (drained["state"], drained["route"]) == ("consumed", "vibe")
    assert "drained.jsonl" in drained["evidence"]


def test_relay_row_by_msg_id_is_delivered_never_consumed(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "digest": DIGEST, "ok": True,
                        "injected": True, "reached_session": "s"}])
    got = ms.lookup("m1", home)
    assert (got["state"], got["route"]) == ("delivered", "relay")
    assert "deliveries.jsonl" in got["evidence"]


def test_relay_row_by_wire_digest_is_delivered(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "digest": DIGEST, "ok": True,
                        "injected": True, "reached_session": "s"}])
    assert ms.lookup(DIGEST, home)["state"] == "delivered"


def test_relay_ok_without_injection_and_mirror_out_are_enqueued(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "a", "ok": True, "queued": True},
                       {"side": "mirror-out", "at": 2, "msg_id": "b", "reached": "peer"}])
    assert ms.lookup("a", home)["state"] == "enqueued"
    assert ms.lookup("b", home)["state"] == "enqueued"


def test_relay_refusal_is_not_delivered_but_unconfirmed_failure_is_unknown(home):
    _deliveries(home, [
        {"side": "relay-in", "at": 1, "msg_id": "refused", "ok": False, "error": "far router refused"},
        {"side": "relay-in", "at": 2, "msg_id": "maybe", "ok": False, "error": "ssh broke", "unconfirmed": True},
        {"side": "relay-in", "at": 3, "msg_id": "noreceipt", "ok": False,
         "error": "leg returned no native receipt"},
    ])
    assert ms.lookup("refused", home)["state"] == "not delivered"
    assert ms.lookup("maybe", home)["state"] == "unknown"
    assert ms.lookup("noreceipt", home)["state"] == "unknown"


@pytest.mark.parametrize("event,state", [("enqueued", "enqueued"), ("held", "enqueued"),
                                         ("injected", "delivered"), ("harvested", "consumed"),
                                         ("failed", "not delivered")])
def test_codex_event_maps_to_state(home, event, state):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": event}])
    got = ms.lookup("c1", home)
    assert (got["state"], got["route"]) == (state, "codex")
    assert f"codex-outcomes.jsonl ({event})" in got["evidence"]


def test_codex_harvest_beats_earlier_rows_and_a_failed_row_in_any_order(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "failed"},
                  {"at": 3, "peer": "p", "msg_id": "c1", "event": "enqueued"}])
    got = ms.lookup("c1", home)
    assert got["state"] == "consumed"
    assert got["evidence"].endswith("(harvested)")


def test_latest_row_within_a_rank_is_cited(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "enqueued"},
                  {"at": 2, "peer": "p", "msg_id": "c1", "event": "held"}])
    assert ms.lookup("c1", home)["evidence"].endswith("(held)")


def test_unknown_id_and_insufficient_evidence_report_unknown_never_not_delivered(home):
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "other", "ok": False, "error": "refused"}])
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "other", "event": "failed"}])
    for key in ("000000000000", "", "   ", None, DIGEST):
        got = ms.lookup(key, home)
        assert got["state"] == "unknown", key
        assert got["route"] is None and got["evidence"] is None


def test_unknown_with_no_journals_at_all(home):
    assert ms.lookup("m1", home)["state"] == "unknown"


def test_torn_and_foreign_rows_are_skipped(home):
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True)
    path.write_text('{"msg_id": "c1", "event": \n[1]\n{"msg_id": "c1", "event": "bogus"}\n'
                    + json.dumps({"at": 1, "peer": "p", "msg_id": "c1", "event": "injected"}) + "\n")
    assert ms.lookup("c1", home)["state"] == "delivered"


def test_lookup_resolves_the_home_from_the_environment(home):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"}])
    assert ms.lookup("c1")["state"] == "consumed"


def test_lookup_spawns_nothing(home, monkeypatch):
    _codex(home, [{"at": 1, "peer": "p", "msg_id": "c1", "event": "harvested"}])
    _deliveries(home, [{"side": "relay-in", "at": 1, "msg_id": "m1", "ok": True, "injected": True,
                        "reached_session": "s"}])

    def boom(*args, **kwargs):
        raise AssertionError("spawn attempted")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "system", boom)
    if hasattr(os, "posix_spawn"):
        monkeypatch.setattr(os, "posix_spawn", boom)
    assert ms.lookup("c1", home)["state"] == "consumed"
    assert ms.lookup("m1", home)["state"] == "delivered"
    assert ms.lookup("nope", home)["state"] == "unknown"
