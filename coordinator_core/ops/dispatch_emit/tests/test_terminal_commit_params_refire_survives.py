"""A refire's re-mint keeps the run's product params, rebound to the new token, for land to read."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

_RUN = "ask-1"
_SCRIPT_A = "scratch/warp/a.workflow.mjs"
_SCRIPT_B = "scratch/warp/b.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _product(token: str, script: str) -> dict:
    return {
        "run_id": _RUN,
        "run_token": token,
        "script_path": script,
        "inline_review": {"verdict": "approved"},
    }


def _first_pass(repo: Path) -> str:
    token = run_token.mint(repo, _RUN, _SCRIPT_A)
    assert chan.materialize(chan.params_path(repo, _RUN), _product(token, _SCRIPT_A))
    return token


def test_refire_remint_leaves_params_with_the_live_token(repo) -> None:
    old = _first_pass(repo)
    new = run_token.mint(repo, _RUN, _SCRIPT_B)
    assert new != old
    written = json.loads(chan.params_path(repo, _RUN).read_text(encoding="utf-8"))
    assert written["run_token"] == new
    assert written["script_path"] == _SCRIPT_B
    assert written["inline_review"] == {"verdict": "approved"}
    assert chan.recorded_land_params(repo, _RUN)["run_token"] == new


def test_recover_after_remint_yields_the_live_token_never_the_spent_one(repo) -> None:
    old = _first_pass(repo)
    new = run_token.mint(repo, _RUN, _SCRIPT_B)
    chan.params_path(repo, _RUN).unlink()
    recovered = chan.recover_params(repo, _RUN)
    assert recovered == chan.params_path(repo, _RUN)
    text = recovered.read_text(encoding="utf-8")
    assert json.loads(text)["run_token"] == new
    assert old not in text


def test_remint_without_recorded_product_params_writes_none(repo) -> None:
    token = run_token.mint(repo, _RUN, _SCRIPT_A)
    halted = {"run_id": _RUN, "run_token": token, "script_path": _SCRIPT_A, "halted_by": "engine-stop"}
    assert chan.materialize(chan.params_path(repo, _RUN), halted)
    run_token.mint(repo, _RUN, _SCRIPT_B)
    assert not chan.params_path(repo, _RUN).exists()
    assert not chan.land_params_path(repo, _RUN).exists()


def test_spent_token_is_not_readmitted_by_the_rebound_params(repo) -> None:
    old = _first_pass(repo)
    run_token.mint(repo, _RUN, _SCRIPT_B)
    recorded = chan.recorded_land_params(repo, _RUN)
    assert recorded["run_token"] != old
    assert not run_token.admits(repo, _RUN, old, _SCRIPT_A)
