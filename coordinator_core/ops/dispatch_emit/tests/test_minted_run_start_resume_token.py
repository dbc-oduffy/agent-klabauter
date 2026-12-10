"""minted_run.start_args binds the token it hands the run script to that script; the predicate path never writes one."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.minted_run import RUN_SCRIPT_SUFFIX

pytestmark = pytest.mark.complete

RUN = "warp-2026-10-16-start-c2-20260101T000000-aaaaaa"
SCRIPT = f"{RUN_DIR_ROOT}/{RUN}{RUN_SCRIPT_SUFFIX}"
OTHER = f"state/warp/{RUN}/resume-script.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script\n", encoding="utf-8")
    return tmp_path


def _start(repo: Path, **kw) -> dict:
    return minted_run.start_args(repo, RUN, wait=False, check_engine=False, **kw)


def test_start_of_a_run_with_no_token_mints_one_bound_to_the_run_script(repo: Path) -> None:
    token = _start(repo)["fire_args"]["runToken"]
    assert run_token.admits(repo, RUN, token, SCRIPT)
    assert run_token.escrowed(repo, RUN) == token


def test_start_rebinds_an_escrow_bound_to_another_script(repo: Path) -> None:
    stale = run_token.mint(repo, RUN, OTHER, sizing_rel="x.yaml")
    assert run_token.escrow(repo, RUN, stale)
    token = _start(repo)["fire_args"]["runToken"]
    assert token != stale
    assert run_token.admits(repo, RUN, token, SCRIPT)
    assert not run_token.admits(repo, RUN, token, OTHER)
    assert run_token._read_rec(repo, RUN)["sizing_rel"] == "x.yaml"


def test_start_keeps_an_escrow_already_bound_to_the_run_script(repo: Path) -> None:
    held = run_token.mint(repo, RUN, SCRIPT)
    assert run_token.escrow(repo, RUN, held)
    assert _start(repo)["fire_args"]["runToken"] == held


def test_predicate_start_reads_the_escrow_and_writes_no_token(repo: Path) -> None:
    assert "runToken" not in _start(repo, mint=False)["fire_args"]
    assert run_token.escrowed(repo, RUN) is None
    stale = run_token.mint(repo, RUN, OTHER)
    assert run_token.escrow(repo, RUN, stale)
    assert _start(repo, mint=False)["fire_args"]["runToken"] == stale
    assert run_token.escrowed(repo, RUN) == stale
