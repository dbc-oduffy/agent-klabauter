"""The submit reply composes without waiting on the orphan reap, and at most one reap per root runs."""

from __future__ import annotations

import threading
from pathlib import Path

from coordinator_core.hooks import submit_engine_ask as sea
from coordinator_core.ops.dispatch_emit import minted_parent


def _patch(monkeypatch, reap):
    monkeypatch.setattr(minted_parent, "reap_orphans", reap)
    monkeypatch.setattr(minted_parent, "find_reusable", lambda root, digest, now: None)
    monkeypatch.setattr(minted_parent, "asks_digest", lambda params: "d")


def test_reply_returns_while_reap_still_running(monkeypatch, tmp_path: Path):
    started, release = threading.Event(), threading.Event()
    calls = []

    def slow_reap(root, now):
        calls.append(root)
        started.set()
        release.wait(10)
        return []

    _patch(monkeypatch, slow_reap)
    try:
        assert sea._reusable_envelope(tmp_path, {}, {}, "") is None
        assert started.wait(5), "reap never started"
        assert not release.is_set()
        # one at a time per root: a second submission does not start another reap
        assert sea._reusable_envelope(tmp_path, {}, {}, "") is None
        assert len(calls) == 1
    finally:
        release.set()


def test_reap_runs_after_reuse_read_and_fault_never_reaches_reply(monkeypatch, tmp_path: Path):
    order = []
    done = threading.Event()

    def bad_reap(root, now):
        order.append("reap")
        done.set()
        raise RuntimeError("boom")

    _patch(monkeypatch, bad_reap)
    monkeypatch.setattr(minted_parent, "find_reusable", lambda root, digest, now: order.append("reuse"))
    assert sea._reusable_envelope(tmp_path, {}, {}, "") is None
    assert done.wait(5)
    assert order == ["reuse", "reap"]
