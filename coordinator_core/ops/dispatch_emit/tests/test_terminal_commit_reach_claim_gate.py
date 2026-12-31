"""dispatch.terminal_commit on an ask run refuses, before commit_v2, a delivery note whose "X reaches Y"
claim the landing tree does not support; a supported or undecidable claim lands and rides the reply."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import reach_claims, run_token, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import DELIVERY_NOTE_DIR
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (
    assert_only_run_records_landed,
    _REVIEWED,
    _SID,
    RUN,
    _git,
    _verdict,
    _write,
    repo,  # noqa: F401  (fixture)
)
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NOTE = f"{DELIVERY_NOTE_DIR}/{RUN}.md"


@pytest.fixture
def tree(repo):  # noqa: F811
    journaled_write(repo, RUN, "lib_wired.py", "def wired_fn():\n    return 1\n")
    journaled_write(repo, RUN, "lib_apart.py", "def apart_fn():\n    return 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "libs")
    journaled_write(repo, RUN, "a.py", "from lib_wired import wired_fn\n\n\ndef a_tool():\n    return wired_fn()\n")
    return repo


def _call(root, token=None) -> dict:
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C9"], "inline_review": _REVIEWED,
        "session_id": _SID, "ledger_verdict": _verdict({"essential": False}), "run_id": RUN,
    }
    if token:
        params["run_token"] = token
    return terminal_commit._handler(params, repo_root=root / ".git")


def test_an_unreachable_claim_refuses_with_head_unmoved_and_the_token_released(tree):
    journaled_write(tree, RUN, NOTE, "# Delivery\n\n`a_tool` reaches `apart_fn`.\n")
    token = run_token.mint(tree, RUN, "run.mjs")
    before = _git(tree, "rev-parse", "HEAD")

    out = _call(tree, token)

    assert out["committed"] is False
    assert out["refused"] == reach_claims.REACH_CLAIM_REFUSED
    assert out["reach_claims"]["unreachable"] and out["reach_claims"]["checked"] == 1
    assert_only_run_records_landed(tree, before)
    assert run_token.admits(tree, RUN, token, "run.mjs") is True


def test_the_wired_twin_lands_and_lists_the_checked_claim(tree):
    journaled_write(tree, RUN, NOTE, "# Delivery\n\n`a_tool` reaches `wired_fn`.\n")

    out = _call(tree)

    assert out["committed"] is True, out
    assert out["reach_claims"] == {"checked": 1, "unreachable": [], "undecidable": []}


def test_an_undecidable_claim_lands_and_is_listed(tree):
    journaled_write(tree, RUN, NOTE, "# Delivery\n\n`a_tool` reaches `ghost_fn`.\n")

    out = _call(tree)

    assert out["committed"] is True, out
    assert len(out["reach_claims"]["undecidable"]) == 1 and not out["reach_claims"]["unreachable"]


def test_an_overrun_judge_lands_with_the_step_owed(tree, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_deadline, reach_claims_tree

    journaled_write(tree, RUN, NOTE, "# Delivery\n\n`a_tool` reaches `apart_fn`.\n")
    before = _git(tree, "rev-parse", "HEAD")

    def overrun(*a, **kw):
        raise land_deadline.LandDeadlineExceeded(reach_claims_tree.GREP_STEP, step=True)

    monkeypatch.setattr(reach_claims_tree, "judge_reach_claims", overrun)
    out = _call(tree)

    assert out["committed"] is True, out
    assert _git(tree, "rev-parse", "HEAD") != before
    assert out["reach_claims"]["owed"] == [reach_claims_tree.GREP_STEP], out
    assert not out["reach_claims"]["unreachable"]
    assert "parked" not in out and out.get("status") != "not-started", out


def test_a_note_with_no_claim_lands_unchanged(tree):
    journaled_write(tree, RUN, NOTE, "# Delivery\n\nNothing to check here.\n")

    out = _call(tree)

    assert out["committed"] is True, out
    assert "reach_claims" not in out


def test_the_appended_verdicts_section_is_never_read_as_a_claim(tree):
    journaled_write(tree, RUN, NOTE, "# Delivery\n\nplain.\n\n## Verdicts\n\n`a_tool` reaches `apart_fn`.\n")

    out = _call(tree)

    assert out["committed"] is True, out
    assert "reach_claims" not in out
