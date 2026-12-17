"""a337bd/9bd151: live runs interleave hunks in one file; the run's own edit, unique in the worktree when it was
made but twice in HEAD (a peer rewrote the other occurrence), is recorded under `paths`, never `unlandable`.
The replay picks the occurrence the worktree's neighbouring lines identify."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, own_edit_journal
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    RECORD,
    RUN,
    SHARED,
    _blob,
    _git,
    _put,
    _recorded,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _text(edits: dict) -> bytes:
    rows = {i: f"line{i}" for i in range(1, 11)}
    rows[3] = rows[8] = "value = 1"
    rows.update(edits)
    return "".join(f"{rows[i]}\n" for i in range(1, 11)).encode("utf-8")


def test_an_edit_made_beside_a_peers_rewrite_of_its_twin_line_is_recorded_not_unlandable(repo) -> None:
    _put(repo, SHARED, _text({}))
    _git(["add", SHARED], repo)
    _git(["commit", "-q", "-m", "shared"], repo)
    # peer run rewrote line 3 first; this run then edited "value = 1" (unique in the worktree at that time)
    _put(repo, SHARED, _text({3: "value = PEER", 8: "value = OWN"}))
    baseline = _git(["hash-object", "-w", "--no-filters", SHARED], repo).strip()
    _put(repo, f"{RECORD}/manifest.json", json.dumps({"rows": [], "write_baseline": {SHARED: baseline}}).encode("utf-8"))
    own_edit_journal.append(repo / RECORD, SHARED, "edit", "value = 1", "value = OWN")

    paths: list = []
    halted_record_commit._record_withheld_own_delta(repo, RECORD, {SHARED: "halt-record-only"}, paths, RUN)

    doc = _recorded(repo)
    assert SHARED not in doc.get("unlandable", [])
    assert _blob(repo, doc["paths"][SHARED]["blob"]) == _text({8: "value = OWN"})


def test_an_edit_whose_twin_line_the_worktree_cannot_tell_apart_stays_unlandable(repo) -> None:
    _put(repo, SHARED, _text({}))
    _git(["add", SHARED], repo)
    _git(["commit", "-q", "-m", "shared"], repo)
    # both occurrences read the same in the worktree, so no occurrence is the run's
    _put(repo, SHARED, _text({3: "value = OWN", 8: "value = OWN"}))
    baseline = _git(["hash-object", "-w", "--no-filters", SHARED], repo).strip()
    _put(repo, f"{RECORD}/manifest.json", json.dumps({"rows": [], "write_baseline": {SHARED: baseline}}).encode("utf-8"))
    own_edit_journal.append(repo / RECORD, SHARED, "edit", "value = 1", "value = OWN")

    paths: list = []
    halted_record_commit._record_withheld_own_delta(repo, RECORD, {SHARED: "halt-record-only"}, paths, RUN)

    assert SHARED in _recorded(repo).get("unlandable", [])
