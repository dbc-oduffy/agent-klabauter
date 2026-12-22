"""The engine's automatic refire (`unlanded_ask.tick`) withholds a diverged-land-ref halt until the ref is reconciled."""

from __future__ import annotations

import time

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask, upstream_behind
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    SIZING, _entries, _run, _stamp, mail, repo,
)

DIVERGED_REASON = "land ref example-operator/x is 3 ahead of and 12 behind origin/x and has unique local commits; reconcile"


def _verdict(state: str, ahead: int = 3, behind: int = 12) -> upstream_behind.Verdict:
    remedy = {"routes": ["isolated-checkout"], "collisions": {}, "next_action": "rebase in the isolated checkout"}
    return upstream_behind.Verdict(state, ahead, behind, "origin/x", None, remedy)


def _halt(repo, now, reason=DIVERGED_REASON, kind="land-ref-diverged"):
    run = f"ask-{_stamp(now - 7200)}"
    _run(repo, run, now=now, stage="halted", marker={"status": "halted", "halted": kind, "reason": reason})
    return run


def test_a_diverged_ref_halt_queues_no_automatic_retry_and_names_the_reason(repo, monkeypatch) -> None:
    now = time.time()
    run = _halt(repo, now)
    monkeypatch.setattr(upstream_behind, "check", lambda root, run_id=None, **_: _verdict(upstream_behind.DIVERGED))

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("suppressed", run)]
    assert acts[0]["reason"] == unlanded_ask.DIVERGED_REF_CAUSE
    assert _entries(repo) == []
    state = unlanded_ask._repos[str(repo.resolve())].sizings
    suppressed = next(iter(state.values()))["suppressed"]
    assert suppressed["run"] == run and "no automatic refire" in suppressed["reason"] and "3 ahead of and 12 behind" in suppressed["reason"]
    notice = unlanded_ask._repos[str(repo.resolve())].notified
    (entry,) = [e for e in notice.values() if e["cause"] == unlanded_ask.DIVERGED_REF_CAUSE]
    assert "rebase in the isolated checkout" in entry["line"]


def test_the_same_halt_refires_once_the_ref_is_reconciled(repo, monkeypatch) -> None:
    now = time.time()
    run = _halt(repo, now)
    monkeypatch.setattr(upstream_behind, "check", lambda root, run_id=None, **_: _verdict(upstream_behind.CURRENT, 0, 0))

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert len(_entries(repo)) == 1


def test_a_halt_of_another_kind_refires_even_while_the_ref_is_diverged(repo, monkeypatch) -> None:
    now = time.time()
    run = _halt(repo, now, reason="never dispatched", kind="minted_without_dispatch")
    monkeypatch.setattr(upstream_behind, "check", lambda root, run_id=None, **_: _verdict(upstream_behind.DIVERGED))

    assert [(a["action"], a["run_id"]) for a in unlanded_ask.tick(repo, now)] == [("refire", run)]


def test_a_queued_attempt_with_no_successor_after_its_deadline_is_reported(repo, monkeypatch) -> None:
    now = time.time()
    run = _halt(repo, now, reason="never dispatched", kind="minted_without_dispatch")
    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]

    unlanded_ask.tick(repo, now + unlanded_ask.TICK_INTERVAL_S + 1)
    notified = unlanded_ask._repos[str(repo.resolve())].notified
    assert not [e for e in notified.values() if e["cause"] == unlanded_ask.SILENT_REFIRE_CAUSE]

    unlanded_ask.tick(repo, now + unlanded_ask.SUCCESSOR_DEADLINE_S + 120)
    (silent,) = [e for e in notified.values() if e["cause"] == unlanded_ask.SILENT_REFIRE_CAUSE]
    assert silent["run"] == run and "no successor fire id" in silent["line"]
