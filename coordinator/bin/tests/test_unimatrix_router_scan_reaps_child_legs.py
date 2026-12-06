"""The router's discovery scan removes the leg record of an agy child conversation that appears after start; an EM's record stays."""
import asyncio
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("router_scan_reaps_child", _BIN / "unimatrix-peer-router.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

CHILD = "180186b2-cea8-4c96-891e-a97c84d686a8"
EM = "82e935ab-0000-4000-8000-000000000001"


def _store(root, conv, data):
    con = sqlite3.connect(root / f"{conv}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (data,))
    con.commit()
    con.close()


@pytest.fixture
def box(monkeypatch):
    d = Path(tempfile.mkdtemp(prefix="prc-", dir="/tmp" if sys.platform != "win32" else None))
    for sub in ("sessions", "eps", "state", "legs", "conversations"):
        (d / sub).mkdir()
    _store(d / "conversations", CHILD, b"\x0a\x10parent_cascade_id\x12\x04abcd")
    _store(d / "conversations", EM, b"\x0a\x03model")
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(d / "conversations"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


async def _adapter(peer, text):
    return text


def test_scan_pass_reaps_a_child_leg_record_written_after_start(box, monkeypatch):
    monkeypatch.setattr(R, "LEG_SCAN_SECONDS", 0.05)

    async def run():
        router = R.Router([], sessions_dir=box / "sessions", state_dir=box / "state", endpoint_dir=box / "eps",
                          adapters={"codex": _adapter, "agy": _adapter}, legs_dir=box / "legs")
        await router.start()
        try:
            for conv in (CHILD, EM):
                (box / "legs" / f"{conv}.json").write_text(json.dumps({"conversation": conv}))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 10
            while (box / "legs" / f"{CHILD}.json").exists() and loop.time() < deadline:
                await asyncio.sleep(0.05)
        finally:
            await router.stop()

    asyncio.run(run())
    assert not (box / "legs" / f"{CHILD}.json").exists()


def test_reap_helper_keeps_an_em_leg_record(box):
    (box / "legs" / f"{EM}.json").write_text(json.dumps({"conversation": EM}))
    (box / "legs" / f"{CHILD}.json").write_text(json.dumps({"conversation": CHILD}))
    assert R.reap_child_leg_records(box / "legs") == [CHILD]
    assert (box / "legs" / f"{EM}.json").exists()
