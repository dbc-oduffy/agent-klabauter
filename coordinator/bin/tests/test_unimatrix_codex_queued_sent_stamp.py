"""A held message coalesced into a Codex native-queue item carries its UTC send time, so a late drain reads as stale."""

import importlib.util
from pathlib import Path

_ROUTER = Path(__file__).resolve().parent.parent / "unimatrix-peer-router.py"


def _router():
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_stamp", _ROUTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_coalesced_item_names_each_send_time_and_the_late_note():
    r = _router()
    router = object.__new__(r.Router)
    t0 = 1_800_000_000.0
    text = r.Router._coalesce(router, [{"sender": "a", "received": t0, "text": "one"},
                             {"sender": "b", "received": t0 + 60, "text": "two"}])
    assert r.QUEUED_LATE_NOTE in text.splitlines()[0]
    assert f"--- 1/2 from a sent {r.sent_stamp(t0)} ---" in text
    assert f"--- 2/2 from b sent {r.sent_stamp(t0 + 60)} ---" in text
