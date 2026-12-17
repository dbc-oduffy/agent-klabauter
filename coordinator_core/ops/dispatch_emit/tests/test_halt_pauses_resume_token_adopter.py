"""halt_pauses._carried_token: the resume token binds the adopting driver, not the session that minted it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261201T000000-aaaaaa"
SIZING = "state/sizings/s.yaml"
PRIOR = "prior-session"
ADOPTER = "adopter-session"
SCRIPT_REL = f"state/warp/{RUN}/{halt_resume_build.COMPOSED_SCRIPT_FILE}"


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    record_dir(root, RUN).mkdir(parents=True)
    return root


def _prior_escrow(repo: Path) -> str:
    old = run_token.mint(repo, RUN, SCRIPT_REL, session_id=PRIOR, sizing_rel=SIZING)
    assert run_token.escrow(repo, RUN, old)
    assert run_token.admits(repo, RUN, old, SCRIPT_REL)
    return old


def _evidence(repo: Path) -> str:
    texts = [p.read_text(encoding="utf-8", errors="replace") for p in record_dir(repo, RUN).rglob("*") if p.is_file()]
    home = run_token._record_home(repo)
    texts += [p.read_text(encoding="utf-8", errors="replace") for p in home.rglob("*") if p.is_file() and "escrow" not in p.parts]
    return "\n".join(texts)


def test_escrow_of_the_prior_session_is_replaced_by_a_token_bound_to_the_adopter(repo) -> None:
    old = _prior_escrow(repo)
    token = halt_pauses._carried_token(repo, RUN, SIZING, ADOPTER)
    assert token and token != old
    record = run_token._read_rec(repo, RUN)
    assert record["session_id"] == ADOPTER and record["sizing_rel"] == SIZING
    assert run_token.admits(repo, RUN, token, SCRIPT_REL)
    assert run_token.escrowed(repo, RUN) == token != old
    assert token not in _evidence(repo) and old not in _evidence(repo)


def test_compose_only_starts_nothing(repo) -> None:
    _prior_escrow(repo)
    before = sorted(p.name for p in record_dir(repo, RUN).rglob("*"))
    halt_pauses._carried_token(repo, RUN, SIZING, ADOPTER)
    assert sorted(p.name for p in record_dir(repo, RUN).rglob("*")) == before
    from coordinator_core.ops.dispatch_emit import halted_run, staged_stall

    assert staged_stall.fire_records_for_run(repo, RUN) == []
    assert halted_run.fire_live(repo, RUN) is False


def test_escrow_already_bound_to_the_resumer_is_returned_unchanged(repo) -> None:
    old = run_token.mint(repo, RUN, SCRIPT_REL, session_id=ADOPTER, sizing_rel=SIZING)
    assert run_token.escrow(repo, RUN, old)
    assert halt_pauses._carried_token(repo, RUN, SIZING, ADOPTER) == old
    assert run_token._read_rec(repo, RUN)["session_id"] == ADOPTER


def test_no_resumer_keeps_the_prior_session_binding(repo) -> None:
    old = _prior_escrow(repo)
    assert halt_pauses._carried_token(repo, RUN, SIZING) == old
    assert run_token._read_rec(repo, RUN)["session_id"] == PRIOR


def test_no_live_record_mints_for_the_resumer(repo) -> None:
    token = halt_pauses._carried_token(repo, RUN, SIZING, ADOPTER)
    assert token and run_token._read_rec(repo, RUN)["session_id"] == ADOPTER
    assert json.loads(run_token._record_path(repo, RUN).read_text(encoding="utf-8"))["script_path"] == SCRIPT_REL
