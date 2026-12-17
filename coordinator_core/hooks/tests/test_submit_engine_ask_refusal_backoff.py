"""A caller refused `resume-foreign-driver` for one run three times in an hour is told to stop, without a fourth log line."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import session_hub_path
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _hso, _payload
from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire_e2e import RUN, SIZING_REL, _run_repo
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import resume_refusal_backoff as backoff
from coordinator_core.session import external_registry, liveness

DRIVER = "01a2556f-fdc7-7611-ada6-f822ebe243f0"


@pytest.fixture
def world(tmp_path, monkeypatch):
    root, rd = _run_repo(tmp_path, status="halted")
    (rd / "run-stage.json").write_text(json.dumps({"stage": "commit", "session_id": DRIVER}), encoding="utf-8")
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (True, "stable-pid"))
    monkeypatch.setattr(external_registry, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(hrr, "engine_sha", lambda: None)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)
    return root


def _submit(root, **extra):
    return mod.evaluate(_payload(root, {"sizing": SIZING_REL, **extra}), emit=_Emit())


def _log_lines(root) -> list:
    path = root / mod.REFUSAL_LOG_REL
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_the_fourth_foreign_driver_refusal_names_the_cap_and_logs_nothing(world):
    for _ in range(backoff.REFUSAL_REPEAT_CAP):
        out = _submit(world)
        assert _hso(out)["permissionDecision"] == "deny" and "driven by session" in _hso(out)["permissionDecisionReason"]
    assert len(_log_lines(world)) == backoff.REFUSAL_REPEAT_CAP
    out = _submit(world)
    reason = _hso(out)["permissionDecisionReason"]
    assert _hso(out)["permissionDecision"] == "deny"
    assert f"resume refused {backoff.REFUSAL_REPEAT_CAP} times" in reason and "stop resubmitting" in reason
    assert "takeover" in reason and "fresh" in reason
    assert len(_log_lines(world)) == backoff.REFUSAL_REPEAT_CAP


def test_a_takeover_arg_passes_the_backoff(world):
    for _ in range(backoff.REFUSAL_REPEAT_CAP + 1):
        _submit(world)
    out = _submit(world, takeover={"reason": "driver is a stuck thread"})
    assert _hso(out)["permissionDecision"] == "allow"
    assert not backoff.capped(world, RUN, "sess-1", time.time())


def test_a_driver_that_died_since_the_last_refusal_passes_despite_the_cap(world, monkeypatch):
    for _ in range(backoff.REFUSAL_REPEAT_CAP + 1):
        _submit(world)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (False, "stable-pid"))
    assert _hso(_submit(world))["permissionDecision"] == "allow"


def test_another_caller_is_not_capped_by_this_callers_refusals(world):
    for _ in range(backoff.REFUSAL_REPEAT_CAP + 1):
        _submit(world)
    out = mod.evaluate(_payload(world, {"sizing": SIZING_REL}, session_id="sess-2"), emit=_Emit())
    assert "stop resubmitting" not in _hso(out)["permissionDecisionReason"]
    assert len(_log_lines(world)) == backoff.REFUSAL_REPEAT_CAP + 1


def test_a_window_old_refusal_does_not_count(tmp_path):
    tmp_path, _ = _run_repo(tmp_path, status="halted")
    for _ in range(backoff.REFUSAL_REPEAT_CAP):
        backoff.note_refusal(tmp_path, RUN, "s", now=1000.0)
    assert backoff.capped(tmp_path, RUN, "s", 1000.0 + backoff.WINDOW_S)
    assert not backoff.capped(tmp_path, RUN, "s", 1000.0 + backoff.WINDOW_S + 1)
    assert backoff.note_refusal(tmp_path, RUN, "s", now=1000.0 + backoff.WINDOW_S + 1) == 1


def test_clear_forgets_the_refusals(tmp_path):
    tmp_path, _ = _run_repo(tmp_path, status="halted")
    for _ in range(backoff.REFUSAL_REPEAT_CAP):
        backoff.note_refusal(tmp_path, RUN, "s", now=1000.0)
    backoff.clear(tmp_path, RUN, "s")
    assert not backoff.capped(tmp_path, RUN, "s", 1000.0)


def test_an_unreadable_ledger_is_not_capped(tmp_path):
    tmp_path, _ = _run_repo(tmp_path, status="halted")
    path = tmp_path / backoff.LEDGER_REL
    path.parent.mkdir(parents=True)
    path.mkdir()  # a directory where the ledger file belongs: every read fails
    assert backoff.capped(tmp_path, RUN, "s", 1000.0) is False
    assert backoff.note_refusal(tmp_path, RUN, "s", now=1000.0) == 0
