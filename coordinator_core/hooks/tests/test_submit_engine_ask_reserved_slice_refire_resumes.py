"""A refire under another engine resumes a halted run that is the sizing's reserved slice run in place; any other
halted run still closes for a fresh mint, and an explicit `fresh` closes the reserved run too."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire import (
    NEW, OLD, RUN, SIZING_REL, _marker, _payload, _repo,
)
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

pytestmark = pytest.mark.complete

OTHER_RESERVED = "ask-20261118T020202-ffffff"


def _route(root, monkeypatch, *, reserved, **args):
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)
    retired: list = []
    params = {"session_id": "s1", "ask": True, "sizing_path": SIZING_REL}
    envelope, result = mod._resume_route(
        root, SIZING_REL, _payload(root, **args), params, "s1", None, reserved_run_id=reserved, retired=retired,
    )
    return envelope, result, retired


def test_a_reserved_slice_run_under_another_engine_resumes_with_no_close(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=OLD)
    envelope, _result, retired = _route(root, monkeypatch, reserved=RUN)
    assert envelope is not None
    assert retired == []
    assert _marker(root)["status"] == "halted"
    assert "superseded_evidence" not in _marker(root)


def test_an_explicit_fresh_still_closes_the_reserved_slice_run(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=OLD)
    envelope, result, retired = _route(root, monkeypatch, reserved=RUN, fresh=True)
    assert (envelope, result) == (None, None)
    assert retired == [RUN]
    assert _marker(root)["status"] == "superseded"


def test_a_non_reserved_run_under_another_engine_still_closes(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=OLD)
    envelope, result, retired = _route(root, monkeypatch, reserved=OTHER_RESERVED)
    assert (envelope, result) == (None, None)
    assert retired == [RUN]
    assert _marker(root)["status"] == "superseded"


def test_a_run_with_no_reservation_under_another_engine_still_closes(tmp_path, monkeypatch):
    root = _repo(tmp_path, stamp=OLD)
    envelope, result, retired = _route(root, monkeypatch, reserved=None)
    assert (envelope, result) == (None, None)
    assert retired == [RUN]
