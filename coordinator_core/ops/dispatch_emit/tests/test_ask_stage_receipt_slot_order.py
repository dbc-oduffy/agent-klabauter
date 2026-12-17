"""ask_stage_receipt: `landed` misses when the slot grant fingerprint or the sizing-wide order changes."""

from __future__ import annotations

import hashlib
import json

from coordinator_core.ops.dispatch_emit import ask_stage_receipt as r


def _stage(tmp_path):
    raw = b'{"a":1}'
    (tmp_path / "manifest.json").write_bytes(raw)
    return {"path": "state/warp/x/manifest.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def test_slot_sha_match_hits_and_change_misses(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h, slot_sha="A")
    assert r.landed(tmp_path, "d1", slot_sha="A") == h
    assert r.landed(tmp_path, "d1", slot_sha="B") is None
    assert r.landed(tmp_path, "d1") is None


def test_receipt_without_slot_sha_misses_once_a_grant_exists(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    assert "slot_sha" not in json.loads((tmp_path / r.RECEIPT_NAME).read_text())
    assert r.landed(tmp_path, "d1") == h
    assert r.landed(tmp_path, "d1", slot_sha="A") is None


def test_order_entries_match_hits_and_change_misses(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h, order_entries=["a", "b"])
    assert r.landed(tmp_path, "d1", order_entries=["a", "b"]) == h
    assert r.landed(tmp_path, "d1", order_entries=["b", "a"]) is None
    assert r.landed(tmp_path, "d1", order_entries=["a"]) is None
    assert r.landed(tmp_path, "d1", order_entries=[]) is None


def test_order_entries_replace_the_run_local_order_file(tmp_path):
    h = _stage(tmp_path)
    (tmp_path / r.ORDER_NAME).write_text('{"x":1}\n')
    r.write(tmp_path, "d1", h, order_entries=["a"])
    (tmp_path / r.ORDER_NAME).write_text('{"x":2}\n')
    assert r.landed(tmp_path, "d1", order_entries=["a"]) == h


def test_defaults_keep_run_local_order_behavior(tmp_path):
    h = _stage(tmp_path)
    (tmp_path / r.ORDER_NAME).write_text('{"x":1}\n')
    r.write(tmp_path, "d1", h)
    assert r.landed(tmp_path, "d1") == h
    (tmp_path / r.ORDER_NAME).write_text('{"x":2}\n')
    assert r.landed(tmp_path, "d1") is None


def test_empty_order_entries_equal_absent_order_file(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    assert r.landed(tmp_path, "d1", order_entries=[]) == h
    r.write(tmp_path, "d2", h, order_entries=[])
    assert r.landed(tmp_path, "d2") == h
