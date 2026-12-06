"""A re-send onto a minted unfired run emitted under another engine sha mints a fresh script under the running sha."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halt_resume_record
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_emit_indeterminate_resend_one_run import sessions  # noqa: F401

ASK = "add the engine drift thing"
RUNNING = "a" * 40
FOREIGN = "b" * 40


def _receipt(reply):
    return json.loads(emission_receipt_path(Path(reply["path"])).read_text(encoding="utf-8"))


def _restamp(reply, sha):
    path = emission_receipt_path(Path(reply["path"]))
    data = json.loads(path.read_text(encoding="utf-8"))
    if sha is None:
        data.pop("engine_sha", None)
    else:
        data["engine_sha"] = sha
    path.write_text(json.dumps(data), encoding="utf-8")


def test_the_emit_stamps_the_running_engine_sha_on_the_script_receipt(repo, sessions, monkeypatch):
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: RUNNING)

    first = emit_op._dispatch_emit({"ask": ASK}, repo)

    assert _receipt(first)["engine_sha"] == RUNNING


def test_a_resend_under_the_same_engine_sha_returns_the_same_run(repo, sessions, monkeypatch):
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: RUNNING)
    first = emit_op._dispatch_emit({"ask": ASK}, repo)

    resent = emit_op._dispatch_emit({"ask": ASK}, repo)

    assert resent["run_id"] == first["run_id"]
    assert resent["deduped"] is True


def test_a_resend_onto_a_run_emitted_under_another_engine_sha_mints_a_fresh_script(repo, sessions, monkeypatch):
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: RUNNING)
    first = emit_op._dispatch_emit({"ask": ASK}, repo)
    _restamp(first, FOREIGN)

    resent = emit_op._dispatch_emit({"ask": ASK}, repo)

    assert resent["run_id"] != first["run_id"]
    assert "deduped" not in resent
    assert resent["path"] != first["path"]
    assert _receipt(resent)["engine_sha"] == RUNNING


def test_an_unstamped_script_receipt_keeps_the_resend(repo, sessions, monkeypatch):
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: RUNNING)
    first = emit_op._dispatch_emit({"ask": ASK}, repo)
    _restamp(first, None)

    resent = emit_op._dispatch_emit({"ask": ASK}, repo)

    assert resent["run_id"] == first["run_id"]
    assert resent["deduped"] is True


def test_an_unknown_running_engine_keeps_the_resend(repo, sessions, monkeypatch):
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: RUNNING)
    first = emit_op._dispatch_emit({"ask": ASK}, repo)
    _restamp(first, FOREIGN)
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: None)

    resent = emit_op._dispatch_emit({"ask": ASK}, repo)

    assert resent["run_id"] == first["run_id"]
    assert resent["deduped"] is True
