"""A hook overrun whose ask-spool write stalls re-reads the spool record: a minted record names its runs and
their `dispatch.minted_run` start route, any other record keeps the stalled-spool refusal."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real

pytestmark = pytest.mark.complete

repo = real.repo
RUN_IDS = ["ask-20261216T213431-19284f", "ask-20261216T213431-600937"]


def _ask(root: Path) -> dict:
    payload = real._payload(root, {"ask": "build the thing", "source": "relayed"})
    payload["tool_use_id"] = "toolu_overrun_minted_1"
    return payload


def _slow_preference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    original = mod._call_preference

    def slow(*args, **kwargs):
        time.sleep(0.7)
        return original(*args, **kwargs)

    monkeypatch.setattr(mod, "_call_preference", slow)


def _seed_minted(root: Path, payload: dict, header_extra: dict) -> str:
    raw = json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8")
    spool_id, _ = record.spool_ask(
        str(root), raw, session_id=payload["session_id"], tool_use_id=payload["tool_use_id"],
        reason="reach-budget-no-run", header_extra=header_extra,
    )
    os.rename(record.entry_path(str(root), spool_id), record.entry_path(str(root), spool_id, record.MINTED_SUFFIX))
    return spool_id


def _stalled_evaluate(root: Path, payload: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """`mod.evaluate` past its answer deadline with the ask-spool write blocked, so the write leg detaches."""
    _slow_preference(monkeypatch)
    release = threading.Event()
    monkeypatch.setattr(mod, "_spool_envelope", lambda *a, **k: release.wait(30) and None)
    try:
        return mod.evaluate(payload, emit=lambda params, r: release.wait(30) and {})
    finally:
        release.set()


def _text(env: dict) -> str:
    hso = env["hookSpecificOutput"]
    return " ".join(str(hso.get(k, "")) for k in ("permissionDecisionReason", "additionalContext"))


@pytest.mark.deliberate_wall_clock(reason="bounds the hook window so the spool write detaches")
def test_stalled_spool_write_over_a_minted_record_names_the_run_ids_and_start_route(repo, monkeypatch):
    payload = _ask(repo)
    _seed_minted(repo, payload, {"run_ids": RUN_IDS})
    env = _stalled_evaluate(repo, payload, monkeypatch)
    text = _text(env)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    for run_id in RUN_IDS:
        assert run_id in text, text
    assert "dispatch.minted_run" in text, text
    assert "unknown" not in text, text


@pytest.mark.deliberate_wall_clock(reason="bounds the hook window so the spool write detaches")
def test_stalled_spool_write_with_no_minted_record_keeps_the_unknown_refusal(repo, monkeypatch):
    env = _stalled_evaluate(repo, _ask(repo), monkeypatch)
    text = _text(env)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert "unknown" in text and "pending ask spool" in text, text


@pytest.mark.deliberate_wall_clock(reason="bounds the hook window so the spool write detaches")
def test_stalled_spool_write_over_a_pending_record_keeps_the_unknown_refusal(repo, monkeypatch):
    payload = _ask(repo)
    raw = json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8")
    record.spool_ask(
        str(repo), raw, session_id=payload["session_id"], tool_use_id=payload["tool_use_id"],
        reason="reach-budget-no-run", header_extra={"run_id": RUN_IDS[0]},
    )
    env = _stalled_evaluate(repo, payload, monkeypatch)
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny", env
    assert "unknown" in _text(env)


def test_minted_run_ids_reads_a_single_run_id_and_never_raises_on_an_unreadable_entry(repo):
    payload = _ask(repo)
    spool_id = _seed_minted(repo, payload, {"run_id": RUN_IDS[0]})
    args = (str(repo), payload["session_id"], payload["tool_use_id"], b"")
    assert record.minted_run_ids(*args) == [RUN_IDS[0]]
    Path(record.entry_path(str(repo), spool_id, record.MINTED_SUFFIX)).write_bytes(b"not a header")
    assert record.minted_run_ids(*args) == []


@pytest.mark.deliberate_wall_clock(reason="bounds the hook window so the spool write detaches")
def test_stalled_spool_write_without_a_tool_use_id_still_names_the_minted_run_ids(repo, monkeypatch):
    payload = _ask(repo)
    del payload["tool_use_id"]
    raw = json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8")
    spool_id, _ = record.spool_ask(
        str(repo), raw, session_id=payload["session_id"], tool_use_id=None,
        reason="reach-budget-no-run", header_extra={"run_ids": RUN_IDS},
    )
    os.rename(record.entry_path(str(repo), spool_id), record.entry_path(str(repo), spool_id, record.MINTED_SUFFIX))
    env = _stalled_evaluate(repo, payload, monkeypatch)
    text = _text(env)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert all(run_id in text for run_id in RUN_IDS), text
    assert "unknown" not in text, text
