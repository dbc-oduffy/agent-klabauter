"""The router's SENT lands in the deliveries journal, so `--status` reads it after the router log rolls past it."""

import importlib.util
import json
from pathlib import Path

_ROUTER = Path(__file__).resolve().parent.parent / "unimatrix-peer-router.py"


def test_a_sent_frame_is_journaled_as_handed(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_sent", _ROUTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    router = object.__new__(mod.Router)
    router.log = lambda *a: None
    router._journal_sent("57", "8c", "mid-1")
    path = mod._core_module("message_status").deliveries_path()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["msg_id"] == "mid-1" and rows[-1]["observed"] == "handed" and rows[-1]["target"] == "8c"
    got = mod._core_module("message_status").lookup("mid-1")
    assert got["state"] == "handed"
