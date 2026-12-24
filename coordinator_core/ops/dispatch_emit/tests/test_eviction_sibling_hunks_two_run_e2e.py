"""Two runs hold LF hunks in one file; run A halts and evicts it. Run B's hunks stay on disk, in B's test-leg
mirror (`own_dirty_tracked_writes`) and across A's restore writers."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import (
    clean_overlay_verify as cov,
    halt_tree_check,
    halt_tree_evict,
    halted_withheld_index,
    peer_hunk_gate,
    review_edits,
    run_write_prints,
)
from coordinator_core.ops.dispatch_emit.halted_record_eviction import EVICTED_PARKED, plan_tree_eviction
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_A = "runA"
RUN_B = "runB"
REC_A = f"state/warp/{RUN_A}"
F = "shared.py"
HEAD_LINES = [f"line {i:02d}\n" for i in range(1, 21)]
B_LINES = [*HEAD_LINES[:17], "line 18 B hunk\n", *HEAD_LINES[18:]]
A_ONLY_LINES = [*HEAD_LINES[:18], "line 19 A hunk\n", *HEAD_LINES[19:]]
BOTH_LINES = [*B_LINES[:18], "line 19 A hunk\n", *B_LINES[19:]]
B_HUNK = "line 18 B hunk"


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _write(root, lines):
    (root / F).write_text("".join(lines), encoding="utf-8", newline="")


def _blob(root, lines):
    return git_objects.write_object(resolve_git_common_dir(root), b"blob", "".join(lines).encode("utf-8"))


@pytest.fixture
def world(tmp_path, monkeypatch):
    """HEAD holds F; B edited line 18 (write print recorded), then A edited the adjacent line 19 (one diff hunk). A halts and evicts F."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    (root / REC_A).mkdir(parents=True)
    (root / f"state/warp/{RUN_B}").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, HEAD_LINES)
    _git(root, "add", F)
    _git(root, "commit", "-q", "-m", "seed")
    head_blob = _git(root, "rev-parse", f"HEAD:{F}").strip()
    (root / f"state/warp/{RUN_B}/manifest.json").write_text(
        json.dumps({"write_baseline": {F: head_blob}, "review_declared_paths": [F]}), encoding="utf-8",
    )
    _write(root, B_LINES)
    run_write_prints.record(root, RUN_B, [F])
    (root / REC_A / "manifest.json").write_text(
        json.dumps({"rows": [], "doc_writes": [], "write_baseline": {F: head_blob}}), encoding="utf-8",
    )
    _write(root, BOTH_LINES)
    monkeypatch.setattr(halt_tree_check, "broken_paths", lambda r, own, ws: {p: "x" for p in own})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    withheld: dict = {}
    eviction = plan_tree_eviction(root, REC_A, [F], {F}, [F], withheld, [])
    assert eviction is not None and withheld == {F: EVICTED_PARKED}
    eviction.apply()
    halted_withheld_index.add_run(root, RUN_A, [F], declared=[F])
    return root, _git(root, "rev-parse", "HEAD").strip()


def test_a_evicting_f_leaves_b_s_hunk_on_disk(world):
    root, _head = world

    assert (root / F).read_text(encoding="utf-8") == "".join(BOTH_LINES)


def test_b_s_test_leg_mirror_carries_f_with_b_s_hunk(world):
    root, head = world

    paths, overrides = cov.own_dirty_tracked_writes(root, RUN_B, head)

    assert F in paths, f"SIBLING-HUNK-DROP at the overlay: F left out of the mirror at HEAD ({paths=})"
    carried = overrides.get(F, (root / F).read_bytes()).decode("utf-8")
    assert B_HUNK in carried


def test_restore_own_delta_leaves_b_s_hunk_in_f(world):
    root, _head = world
    delta = _blob(root, A_ONLY_LINES)
    (root / REC_A / "withheld-own-delta.json").write_text(
        json.dumps({"paths": {F: {"blob": delta}}}), encoding="utf-8",
    )
    before = (root / F).read_bytes()

    result = halt_tree_evict.restore_own_delta(root, root / REC_A, RUN_A)

    assert result[F]["status"] != "restored", result
    assert (root / F).read_bytes() == before
    assert B_HUNK in (root / F).read_text(encoding="utf-8")


def test_restore_of_the_parked_bytes_leaves_b_s_hunk_in_f(world):
    root, _head = world
    before = (root / F).read_bytes()

    halt_tree_evict.restore(root, root / REC_A, owned_paths=[F])

    assert (root / F).read_bytes() == before
    assert B_HUNK in (root / F).read_text(encoding="utf-8")
