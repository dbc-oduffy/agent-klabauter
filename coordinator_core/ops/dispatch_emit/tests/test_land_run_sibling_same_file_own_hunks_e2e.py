"""Falsifier: two LIVE runs (no halt record, no `withheld-own-delta.json`) each declare one shared file and
journal a disjoint hunk in it; `dispatch.land_run` at default arguments lands the run's own hunk only, in
either order, leaving the sibling's hunk in the worktree and returning no refusal. A run with no journal is
refused instead, and its line never rides the sibling's commit."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import live_run_writes, run_token
from coordinator_core.ops.dispatch_emit.own_edit_journal import JOURNAL_FILE
from coordinator_core.ops.dispatch_emit.tests.test_land_run_two_runs_one_file_both_land_e2e import (  # noqa: F401
    A_ONLY,
    B_ONLY,
    BOTH,
    RUNS,
    SHARED,
    _blob_text,
    _build,
    _git,
    _isolated_system_temp,
    _land,
    _measure,
    _rec,
    _scratch,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_unclaimed_peer_dirt_own_hunks import SELF

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REFUSAL_MARKERS = ("peer hunks split out", "overlay_inseparable")


def _assert_not_refused(out: dict) -> None:
    text = json.dumps(out)
    assert out.get("committed") is True, out
    assert not out.get("refused"), out
    for marker in _REFUSAL_MARKERS:
        assert marker not in text, out


def _make_live(root, run: str) -> None:
    """Run `run` is live to its sibling: its token is minted, and its staged manifest names SHARED in the live-run
    index and in its record dir (the footprint and the declared write set a sibling's landing reads)."""
    path = root / _scratch(run) / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["review_declared_paths"] = [SHARED]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (root / _rec(run) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    minted = run_token.mint(root, RUNS[run]["id"], f"{RUNS[run]['id']}.mjs", session_id=SELF)
    assert minted and run_token.is_live(root, RUNS[run]["id"])
    live_run_writes.index_stage(root, RUNS[run]["id"], manifest)


def _land_live_in_order(root, order: str) -> None:
    _build(root, pre_halted=False)
    for run in RUNS:
        _make_live(root, run)
    for run in RUNS:
        assert not (root / f"state/warp/{RUNS[run]['id']}/withheld-own-delta.json").exists()
    head = _git(root, "rev-parse", "HEAD").strip()
    expect_blob = {order[0]: A_ONLY if order[0] == "A" else B_ONLY, order[1]: BOTH}
    for run in order:
        _measure(root, run)
        other = "B" if run == "A" else "A"
        out = _land(root, run)

        _assert_not_refused(out)
        sha = out["sha"]
        assert _blob_text(root, f"{sha}:{SHARED}") == expect_blob[run]
        diff = _git(root, "diff", head, sha, "--", SHARED)
        assert RUNS[run]["new"].strip() in diff, diff
        if run == order[0]:
            assert RUNS[other]["new"].strip() not in diff, diff
            assert (root / SHARED).read_text(encoding="utf-8") == BOTH
            assert RUNS[other]["new"] in (root / SHARED).read_text(encoding="utf-8")
        head = sha
    assert _git(root, "show", f"HEAD:{SHARED}") == BOTH


def test_two_live_runs_in_one_file_a_lands_own_hunk_first(repo) -> None:  # noqa: F811
    _land_live_in_order(repo, "AB")


def test_two_live_runs_in_one_file_b_lands_own_hunk_first(repo) -> None:  # noqa: F811
    _land_live_in_order(repo, "BA")


def _land_live_with_a_unjournaled(root, order: str) -> None:
    """A has no journal, so nothing proves its line: A is refused and told the accept call, or, while B still claims
    a line of the path, to land B first; B lands its own hunk only, and A's unproven line stays in the worktree."""
    _build(root, pre_halted=False)
    for run in RUNS:
        _make_live(root, run)
    (root / _rec("A") / JOURNAL_FILE).unlink()
    for run in order:
        _measure(root, run)
        at_head = _git(root, "show", f"HEAD:{SHARED}")
        out = _land(root, run)
        if run == "A":
            assert not out.get("committed"), out
            step = "land that run first" if order.index("A") < order.index("B") else "dispatch.restore_evicted"
            assert "no record of this run wrote" in out["error"] and step in out["error"], out
            assert _git(root, "show", f"HEAD:{SHARED}") == at_head
        else:
            _assert_not_refused(out)
            assert _blob_text(root, f"{out['sha']}:{SHARED}") == B_ONLY
        assert (root / SHARED).read_text(encoding="utf-8") == BOTH
    assert RUNS["A"]["new"].strip() not in _git(root, "show", f"HEAD:{SHARED}")


def test_two_live_runs_a_without_journal_is_refused_and_b_lands_own_hunk(repo) -> None:  # noqa: F811
    _land_live_with_a_unjournaled(repo, "AB")


def test_two_live_runs_b_first_a_without_journal_lands_own_hunk(repo) -> None:  # noqa: F811
    _land_live_with_a_unjournaled(repo, "BA")
