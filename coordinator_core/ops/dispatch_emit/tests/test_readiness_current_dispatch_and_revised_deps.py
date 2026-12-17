"""A staged manifest is reused only while the run's recorded dependency order is the one it was staged under."""

from __future__ import annotations

import hashlib

from coordinator_core.ops.dispatch_emit import ask_stage_receipt as r
from coordinator_core.ops.dispatch_emit import run_order


def _stage(tmp_path, text='{"rows":[]}'):
    raw = text.encode("ascii")
    (tmp_path / "manifest.json").write_bytes(raw)
    return {"path": "state/warp/x/manifest.json", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def test_unrevised_order_keeps_the_staged_manifest(tmp_path):
    run_order.record(tmp_path, ["W2", "W1"], "2026-12-14T21:00:00Z")
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    assert r.landed(tmp_path, "d1") == h


def test_no_order_ever_recorded_keeps_the_staged_manifest(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    assert r.landed(tmp_path, "d1") == h


def test_revised_order_after_stage_forces_recompose(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    run_order.record(tmp_path, ["W2", "W1"], "2026-12-14T21:12:00Z")
    assert r.landed(tmp_path, "d1") is None
    assert r.partial(tmp_path) is False


def test_order_changed_again_after_stage_forces_recompose(tmp_path):
    run_order.record(tmp_path, ["W2", "W1"], "2026-12-14T21:00:00Z")
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    run_order.record(tmp_path, ["W1", "W2"], "2026-12-14T21:13:00Z")
    assert r.landed(tmp_path, "d1") is None


def test_restage_under_the_revised_order_is_reusable_again(tmp_path):
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    run_order.record(tmp_path, ["W2", "W1"], "2026-12-14T21:12:00Z")
    assert r.landed(tmp_path, "d1") is None
    r.write(tmp_path, "d1", h)
    assert r.landed(tmp_path, "d1") == h


def test_cleared_order_after_stage_forces_recompose(tmp_path):
    run_order.record(tmp_path, ["W2", "W1"], "2026-12-14T21:00:00Z")
    h = _stage(tmp_path)
    r.write(tmp_path, "d1", h)
    (tmp_path / run_order.ORDER_FILE).unlink()
    assert r.landed(tmp_path, "d1") is None
