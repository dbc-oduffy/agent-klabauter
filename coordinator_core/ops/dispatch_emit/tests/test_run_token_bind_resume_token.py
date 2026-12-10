"""run_token.bind_resume_token: the token a resume script launches with is bound to that script."""

from __future__ import annotations

import json
import time
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-1"
A = "scratch/warp/ask-1.workflow.mjs"
B = "state/warp/ask-1/resume-script.workflow.mjs"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _age(repo: Path, seconds: float) -> None:
    path = run_token._record_path(repo, RUN)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - seconds
    path.write_text(json.dumps(record), encoding="utf-8")


def _halt(repo: Path) -> None:
    halted_run.write_halt_marker(record_dir(repo, RUN), halted="criterion_not_met", sizing_rel=None, run_base_sha=None)


def test_escrow_bound_to_other_script_is_replaced_by_carry_prior_mint(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    old = run_token.mint(repo, RUN, A, session_id="s1", sizing_rel="x.yaml")
    run_token.escrow(repo, RUN, old)
    token = run_token.bind_resume_token(repo, RUN, B)
    assert token and token != old
    assert run_token.admits(repo, RUN, token, B)
    assert run_token.escrowed(repo, RUN) == token
    assert not run_token.admits(repo, RUN, token, A)
    record = run_token._read_rec(repo, RUN)
    assert record["session_id"] == "s1" and record["sizing_rel"] == "x.yaml"


def test_admitted_escrow_is_returned_unchanged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    held = run_token.mint(repo, RUN, B)
    run_token.escrow(repo, RUN, held)
    assert run_token.bind_resume_token(repo, RUN, B) == held
    assert run_token.admits(repo, RUN, held, B)


def test_past_ttl_escrow_bound_to_script_is_reminted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    held = run_token.mint(repo, RUN, B)
    run_token.escrow(repo, RUN, held)
    _age(repo, run_token.TTL_SECONDS + 60)
    token = run_token.bind_resume_token(repo, RUN, B)
    assert token and token != held
    assert run_token.admits(repo, RUN, token, B)


def test_fresh_escrow_minted_before_halt_marker_is_reminted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    held = run_token.mint(repo, RUN, B)
    run_token.escrow(repo, RUN, held)
    _halt(repo)
    assert not run_token.admits(repo, RUN, held, B)
    token = run_token.bind_resume_token(repo, RUN, B)
    assert token and token != held
    assert run_token.halt_admits(repo, RUN, token, B)


def test_failed_mint_returns_none(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)

    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(run_token, "mint", boom)
    assert run_token.bind_resume_token(repo, RUN, B) is None


def test_failed_escrow_returns_none(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(run_token, "escrow", lambda *a, **k: False)
    assert run_token.bind_resume_token(repo, RUN, B) is None


def test_explicit_identity_overrides_prior(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_token.mint(repo, RUN, A, session_id="s1", sizing_rel="x.yaml")
    token = run_token.bind_resume_token(repo, RUN, B, session_id="s2", sizing_rel="y.yaml")
    assert token
    record = run_token._read_rec(repo, RUN)
    assert record["session_id"] == "s2" and record["sizing_rel"] == "y.yaml"
