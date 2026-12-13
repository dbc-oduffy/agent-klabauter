"""--status reconciles router-log delivery events (HANDED-ON-SEND, INJECTED, HARVESTED) by message id or wire digest, tail-bounded."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status  # noqa: E402

DIGEST = "a4a9c0c768a7"
PEER = "claude-unreal-holode-codex-machine-a-171"
FILLER = "20:00:00 DISCOVER-CYCLE cpu_ms=171.875 files=1343 bytes=837152 check_control_socket=0.0 refresh_discovered=125.0\n"


def _write_log(home, lines, pad_bytes=0):
    path = message_status.router_log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        if pad_bytes:
            handle.write(FILLER * (pad_bytes // len(FILLER) + 1))
        handle.writelines(line + "\n" for line in lines)
    return path


def test_handed_on_send_only_reads_handed(tmp_path):
    _write_log(tmp_path, [f"20:29:57 HANDED-ON-SEND {PEER} {DIGEST} latency_s=33.8"])
    result = message_status.lookup(DIGEST, tmp_path)
    assert result["state"] == "handed"
    assert result["route"] == "router-log"
    assert "HANDED-ON-SEND" in result["evidence"]
    assert "unknown" not in message_status.describe(result)


def test_delivery_event_outranks_earlier_not_handed(tmp_path):
    deliveries = message_status.deliveries_path(tmp_path)
    deliveries.parent.mkdir(parents=True, exist_ok=True)
    deliveries.write_text(json.dumps({"msg_id": DIGEST, "ok": False, "error": "refused: no live session"}) + "\n")
    assert message_status.lookup(DIGEST, tmp_path)["state"] == "not_handed"
    _write_log(tmp_path, [f"20:29:57 HANDED-ON-SEND {PEER} {DIGEST} latency_s=33.8"])
    assert message_status.lookup(DIGEST, tmp_path)["state"] == "handed"


def test_injected_and_harvested_with_joined_ids(tmp_path):
    _write_log(tmp_path, [
        f"20:29:57 HANDED-ON-SEND {PEER} {DIGEST} latency_s=33.8",
        f"20:30:10 INJECTED {PEER} {DIGEST} echo=20:30:10 latency_s=47.0",
    ])
    assert message_status.lookup(DIGEST, tmp_path)["state"] == "queued"
    _write_log(tmp_path, [f"20:31:00 HARVESTED {PEER} deadbeef0001,{DIGEST} an answer with {DIGEST} inside"])
    result = message_status.lookup(DIGEST, tmp_path)
    assert result["state"] == "queued"
    assert result["detail"]["event"] == "HARVESTED"


def test_key_only_in_free_text_or_absent_is_unknown(tmp_path):
    _write_log(tmp_path, [f"20:31:00 HARVESTED {PEER} deadbeef0001 mentions {DIGEST} in the reply text"])
    assert message_status.lookup(DIGEST, tmp_path)["state"] == "unknown"
    assert message_status.lookup("ffffffffffff", tmp_path)["state"] == "unknown"


def test_missing_log_is_unknown(tmp_path):
    assert message_status.lookup(DIGEST, tmp_path)["state"] == "unknown"


def test_event_beyond_tail_bound_is_not_read_and_tail_is_fast(tmp_path):
    pad = message_status.ROUTER_LOG_TAIL_BYTES + 4 * 1024 * 1024
    path = message_status.router_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(f"20:00:00 HANDED-ON-SEND {PEER} oldoldold123 latency_s=1.0\n")
        handle.write(FILLER * (pad // len(FILLER) + 1))
        handle.write(f"20:29:57 HANDED-ON-SEND {PEER} {DIGEST} latency_s=33.8\n")
    started = time.perf_counter()
    result = message_status.lookup(DIGEST, tmp_path)
    elapsed = time.perf_counter() - started
    assert result["state"] == "handed"
    assert elapsed < 0.5
    assert message_status.lookup("oldoldold123", tmp_path)["state"] == "unknown"


def test_send_status_cli_reports_handed_not_unknown(tmp_path):
    _write_log(tmp_path, [f"20:29:57 HANDED-ON-SEND {PEER} {DIGEST} latency_s=33.8"], pad_bytes=message_status.ROUTER_LOG_TAIL_BYTES + 1024 * 1024)
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(tmp_path))
    proc = subprocess.run(
        [sys.executable, str(BIN / "unimatrix-send.py"), "--status", DIGEST],
        capture_output=True, text=True, env=env, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (proc.stdout + proc.stderr).lower()
    assert "handed" in out, out
    assert "unknown" not in out, out
