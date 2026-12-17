"""A session's own terminal launcher never blocks its refire; takeover and fresh retire only a holder that is not live."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import resume_gate, run_token, run_token_retire
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261210T111502-de3795"
ME = "sess-me"
OTHER = "sess-other"
FIRE = {"fire_id": "wf_1", "pid": 99999, "exit_code": 0}


@pytest.fixture(autouse=True)
def _not_warm_served(monkeypatch):
    monkeypatch.delenv("COORDINATOR_EXECUTION_ROUTE", raising=False)


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _hold(repo: Path, session: str) -> None:
    run_token.mint(repo, RUN, "/s.js", session_id=session, kind="ask", launcher_pid=os.getppid())


def _remint(repo: Path, session: str = ME, **params) -> str:
    return run_token_retire.mint_retiring_terminal_holder(
        repo, RUN, "/s.js", caller_session=session, params=params,
        session_id=session, kind="ask", carry_prior=True,
    )


def _verdict(live: bool):
    return lambda root, sid, run_id=None: {"session": sid, "live": live, "basis": "stable-pid", "dead": not live, "evidence": {}}


def test_own_session_terminal_fire_remints(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, ME)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    before = run_token._read_rec(repo, RUN)
    assert isinstance(_remint(repo), str)
    after = run_token._read_rec(repo, RUN)
    assert after is not None and after != before
    assert after["session_id"] == ME


def test_retire_names_basis_in_receipt(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, ME)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    assert run_token_retire.retire_terminal_holder(repo, RUN, caller_session=ME, takeover_reason=None, fresh=False)
    receipt = json.loads(run_token._record_path(repo, RUN, retired=True).read_text(encoding="utf-8"))
    assert receipt["retired_cause"]["basis"] == run_token_retire.BASIS_OWN_TERMINAL_FIRE
    assert run_token._read_rec(repo, RUN) is None


def test_own_session_live_fire_still_refuses(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, ME)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: None)
    with pytest.raises(run_token.RunInFlight):
        _remint(repo, takeover={"reason": "x"}, fresh=True)
    assert run_token._read_rec(repo, RUN) is not None


@pytest.mark.parametrize("params", [{}, {"takeover": {"reason": "why"}}, {"fresh": True}])
def test_foreign_live_holder_refuses_even_with_takeover_or_fresh(tmp_path, monkeypatch, params):
    repo = _repo(tmp_path)
    _hold(repo, OTHER)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    monkeypatch.setattr(resume_gate, "driver_verdict", _verdict(True))
    with pytest.raises(run_token.RunInFlight):
        _remint(repo, **params)
    assert run_token._read_rec(repo, RUN)["session_id"] == OTHER


def test_foreign_dead_holder_without_takeover_or_fresh_refuses(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, OTHER)
    monkeypatch.setattr(resume_gate, "driver_verdict", _verdict(False))
    with pytest.raises(run_token.RunInFlight):
        _remint(repo)


def test_foreign_dead_holder_with_takeover_reminted_and_logged(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, OTHER)
    monkeypatch.setattr(resume_gate, "driver_verdict", _verdict(False))
    assert isinstance(_remint(repo, takeover={"reason": "holder gone"}), str)
    row = json.loads((record_dir(repo, RUN) / resume_gate.TAKEOVER_LOG).read_text(encoding="utf-8").splitlines()[-1])
    assert (row["from_session"], row["to_session"], row["reason"]) == (OTHER, ME, "holder gone")


def test_foreign_dead_holder_with_fresh_reminted(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, OTHER)
    monkeypatch.setattr(resume_gate, "driver_verdict", _verdict(False))
    assert isinstance(_remint(repo, fresh=True), str)


def test_changed_write_retired_signature_fails_closed(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, ME)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    monkeypatch.setattr(run_token, "_write_retired", lambda repo_root, run_id, record, cause, extra: None)
    assert not run_token_retire.retire_terminal_holder(repo, RUN, caller_session=ME, takeover_reason=None, fresh=False)
    assert run_token._read_rec(repo, RUN) is not None


def _gate(repo: Path, monkeypatch, args: dict) -> None:
    monkeypatch.setattr(resume_gate, "resolve_resume", lambda root, run_id, caller, reason: ({"session": "prior"}, None))
    monkeypatch.setattr(resume_gate, "_rebind_baton", lambda root, run_id: None)
    monkeypatch.setattr(resume_gate, "record_takeover", lambda *a, **k: None)
    resume_gate.gate_resume(repo, RUN, ME, args, None)


def test_gate_resume_retires_own_terminal_holder_and_escrows(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, ME)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    _gate(repo, monkeypatch, {"takeover": {"reason": "refire"}})
    assert run_token.escrowed(repo, RUN) is not None


def test_gate_resume_still_refuses_foreign_live_holder(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _hold(repo, OTHER)
    monkeypatch.setattr(resume_gate, "_terminal_fire_evidence", lambda root, run_id: FIRE)
    monkeypatch.setattr(resume_gate, "driver_verdict", _verdict(True))
    with pytest.raises(resume_gate.ResumeRefused):
        _gate(repo, monkeypatch, {"takeover": {"reason": "refire"}})
    assert run_token._read_rec(repo, RUN)["session_id"] == OTHER
