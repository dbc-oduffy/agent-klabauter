"""A sizing emit whose unhoisted script is over the byte cap hoists inside its one compose: one run id is
minted and reported, so `dispatch.minted_run start` finds the run and no second run exists."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import ask_compose, minted_run, op, prompt_fragments, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

repo = real.repo
OVER_CAP = "composed ask script is over the Workflow runner's 100-byte cap: 200 bytes"


def _params() -> dict:
    return {"session_id": "sess-real-emit", "ask": True, "sizing_path": real.REL}


@pytest.fixture
def passes() -> list:
    """The `HOIST_ENABLED` value of each script-assembly pass."""
    return []


@pytest.fixture
def minted(monkeypatch: pytest.MonkeyPatch, passes: list) -> list:
    """Every run id a token mint names; the unhoisted assembly pass is over the byte cap, as for a large sizing."""
    ids: list = []
    real_mint = run_token.mint
    real_pass = ask_compose._finish_script_pass

    def mint(root, run_id, *args, **kwargs):
        ids.append(run_id)
        return real_mint(root, run_id, *args, **kwargs)

    def finish_pass(*args):
        passes.append(prompt_fragments.HOIST_ENABLED)
        if not prompt_fragments.HOIST_ENABLED:
            raise ask_compose._OverCap(OVER_CAP, None, "")
        return real_pass(*args)

    monkeypatch.setattr(run_token, "mint", mint)
    monkeypatch.setattr(ask_compose, "_finish_script_pass", finish_pass)
    return ids


def test_over_cap_re_emit_keeps_the_id_the_first_attempt_minted(repo, minted, passes) -> None:
    real._put_sizing(repo)
    result = mod._default_emit(_params(), repo)

    assert passes == [False, True], passes  # over the cap unhoisted, reassembled hoisted in the same compose
    assert len(minted) == 1, minted
    assert result["run_id"] == minted[0]
    assert [p.name for p in (repo / RECORD_DIR_ROOT).iterdir() if p.is_dir()] == [minted[0]]
    started = minted_run._handler({"run_id": minted[0], "action": "start"}, repo)
    assert started["ok"] is True, started


def test_the_hook_emit_leaves_no_fresh_run_id_behind(repo, minted) -> None:
    real._put_sizing(repo)
    mod._default_emit(_params(), repo)
    assert op.FRESH_RUN_ID.get() is None


def test_a_direct_emit_publishes_the_id_it_minted_through_fresh_run_id(repo, minted) -> None:
    real._put_sizing(repo)
    prompt_fragments.HOIST_ENABLED = True
    try:
        first = op._dispatch_emit(_params(), repo)
    finally:
        prompt_fragments.HOIST_ENABLED = False
    assert first["run_id"] == minted[0]
    assert op.FRESH_RUN_ID.get() == first["run_id"]


def test_a_preminted_id_of_another_sizing_is_refused(repo, minted) -> None:
    real._put_sizing(repo)
    other = "warp-some-other-sizing-20261116T104247-1c98e2"
    with pytest.raises(ValueError, match="preminted_run_id"):
        op._dispatch_emit({**_params(), "preminted_run_id": other}, repo)
    assert minted == []
