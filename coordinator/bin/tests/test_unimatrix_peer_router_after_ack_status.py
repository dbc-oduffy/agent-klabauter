"""An after-ack native-discovery turn outcome reaches `unimatrix-send --status` for the sender's message id."""
import asyncio
import importlib.util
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
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_after_ack", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

from _unimatrix import message_status as ms  # noqa: E402

MUSE_TARGET = "937387b3-0000-4000-8000-000000000001"


def _inbound(router, peer, msg_id):
    frame = pr._contract().build_frame("/origin", "external", "ping")
    frame["msg_id"] = msg_id

    async def go():
        ack = await router._dispatch({"op": "inbound", "peer": peer, "frame": frame})
        await asyncio.gather(*list(router.tasks))
        return ack

    return asyncio.run(go())


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


def _router(home, vendor, target, adapter=None):
    return pr.Router([{"name": f"{vendor}-root", "vendor": vendor, "target": target}], sessions_dir=home,
                     state_dir=home / "state", adapters={vendor: adapter} if adapter else None)


def test_unenrolled_muse_refusal_after_ack_reads_failed_naming_vendor_target_reason(home):
    router = _router(home, "muse", MUSE_TARGET)
    assert _inbound(router, "muse-root", "m-muse-1") == {"ok": True}
    result = ms.lookup("m-muse-1", home)
    assert result["state"] == "not_handed" and result["route"] == "after-ack"
    words = ms.describe(result)
    assert "muse" in words and MUSE_TARGET in words and "failed after the router acked" in words
    assert result["detail"]["error"] in words


def test_mistral_turn_exception_after_ack_reads_failed_with_the_reason(home):
    async def adapter(peer, text):
        raise RuntimeError("mistral socket gone")

    router = _router(home, "mistral", "mistral-session", adapter)
    assert _inbound(router, "mistral-root", "m-mis-1") == {"ok": True}
    result = ms.lookup("m-mis-1", home)
    assert result["state"] == "not_handed"
    words = ms.describe(result)
    assert "mistral" in words and "mistral-session" in words and "mistral socket gone" in words


def test_successful_after_ack_turn_reads_delivered(home):
    async def adapter(peer, text):
        return {"queued": True, "msg_id": "native-id"}

    router = _router(home, "mistral", "mistral-session", adapter)
    assert _inbound(router, "mistral-root", "m-ok-1") == {"ok": True}
    result = ms.lookup("m-ok-1", home)
    assert result["state"] == "handed" and result["route"] == "after-ack"
    assert ms.describe(result).startswith("delivered to mistral mistral-session")


def test_a_failed_after_ack_turn_outranks_the_senders_own_handed_row(home):
    deliveries = ms.deliveries_path(home)
    deliveries.parent.mkdir(parents=True, exist_ok=True)
    deliveries.write_text('{"msg_id": "m-race-1", "ok": true, "side": "mirror-out"}\n')
    assert ms.lookup("m-race-1", home)["state"] == "handed"
    _inbound(_router(home, "muse", MUSE_TARGET), "muse-root", "m-race-1")
    assert ms.lookup("m-race-1", home)["state"] == "not_handed"


def test_no_msg_id_writes_no_row_and_the_ack_still_returns(home):
    router = _router(home, "muse", MUSE_TARGET)
    frame = pr._contract().build_frame("/origin", "external", "ping")
    frame["msg_id"] = None

    async def go():
        ack = await router._dispatch({"op": "inbound", "peer": "muse-root", "frame": frame})
        await asyncio.gather(*list(router.tasks))
        return ack

    assert asyncio.run(go()) == {"ok": True}
    assert not ms.after_ack_outcomes_path(home).exists()


def test_status_cli_prints_the_after_ack_failure(home):
    _inbound(_router(home, "muse", MUSE_TARGET), "muse-root", "m-cli-1")
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home))
    out = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", "m-cli-1"],
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "not handed" in out.stdout and "muse" in out.stdout and "after-ack-outcomes.jsonl (turn-failed)" in out.stdout


def test_status_reconciles_router_restart_expiry_and_late_receipt(home):
    from _unimatrix import observed_state

    mid = "m-expired-after-acceptance"
    log = ms.router_log_path(home)
    log.parent.mkdir(parents=True)
    log.write_text(f"17:00:00 SENT sender -> codex-root {mid}\n", encoding="utf-8")
    status = ms.codex_outcomes_path(home)
    status.write_text(json.dumps({"msg_id": mid, "event": "held", "peer": "codex-root"}) + "\n", encoding="utf-8")
    assert ms.lookup(mid, home)["state"] == "queued"
    with status.open("a", encoding="utf-8") as journal:
        journal.write(json.dumps({"msg_id": mid, "event": "failed", "outcome": ms.HELD_EXPIRED_RESTART}) + "\n")
    out = subprocess.run(
        [sys.executable, "-B", str(BIN / "unimatrix-send.py"), "--status", mid],
        capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    assert "never delivered" in out.stdout
    assert observed_state.write_seen(mid + "-other", "codex", "session", home)
    assert ms.lookup(mid, home)["state"] == "not_handed"
    assert observed_state.write_seen(mid, "codex", "session", home)
    assert ms.lookup(mid, home)["state"] == "seen"
