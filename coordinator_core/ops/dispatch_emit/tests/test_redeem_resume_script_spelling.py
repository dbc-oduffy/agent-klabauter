"""The token-redeem step admits a run's other engine script spelling and still refuses any other script."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE

RUN = "warp-2026-12-10-redeem-spelling-aaaaaa-20261210T100000-abcdef"
OTHER = "warp-2026-12-10-redeem-spelling-aaaaaa-20261210T100000-fedcba"
SCRATCH = f"scratch/warp/{RUN}.workflow.mjs"
RESUME = f"state/warp/{RUN}/{RESUME_SCRIPT_FILE}"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.mark.parametrize(
    "minted, presented",
    [(SCRATCH, RESUME), (RESUME, SCRATCH)],
    ids=["scratch-record-resume-spelling", "resume-record-scratch-spelling"],
)
def test_redeem_admits_the_runs_other_engine_spelling(repo, minted, presented) -> None:
    token = run_token.mint(repo, RUN, minted)
    assert run_token.redeem(repo, RUN, token, presented)
    run_token.release(repo, RUN, token, presented)
    assert run_token.redeem(repo, RUN, token, minted)


def test_claim_is_held_and_consumed_under_the_other_spelling(repo) -> None:
    token = run_token.mint(repo, RUN, SCRATCH)
    identity = run_token.redeem_claim(repo, RUN, token, RESUME)
    assert identity is not None
    assert run_token.holds_claim(repo, RUN, token, RESUME, identity)
    assert run_token.holds_claim(repo, RUN, token, SCRATCH, identity)


@pytest.mark.parametrize(
    "presented",
    [
        f"scratch/warp/{OTHER}.workflow.mjs",
        f"state/warp/{OTHER}/{RESUME_SCRIPT_FILE}",
        f"state/warp/{RUN}/other.workflow.mjs",
        "scratch/warp/unrelated.workflow.mjs",
    ],
)
def test_redeem_still_refuses_any_other_script(repo, presented) -> None:
    token = run_token.mint(repo, RUN, SCRATCH)
    assert not run_token.redeem(repo, RUN, token, presented)
    assert run_token.redeem(repo, RUN, token, SCRATCH)


def test_redeem_still_refuses_a_wrong_token_under_the_other_spelling(repo) -> None:
    run_token.mint(repo, RUN, SCRATCH)
    assert not run_token.redeem(repo, RUN, "0" * 32, RESUME)
