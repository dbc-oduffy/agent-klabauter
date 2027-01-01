"""a337bd/9bd151: live runs interleave hunks in one file; an own edit whose old text stands twice in HEAD (a peer
rewrote the other occurrence) is refused and named under `unlandable`: picking an occurrence would guess whose
line it is."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, own_delta_live, own_edit_journal
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    RECORD,
    RUN,
    SHARED,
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


def test_an_edit_made_beside_a_peers_rewrite_of_its_twin_line_is_named_unlandable(repo) -> None:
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
    assert doc["unlandable"] == [SHARED] and SHARED not in doc["paths"]
    delta = own_delta_live.derive_own_delta(repo, RUN, [SHARED])[SHARED]
    assert delta.image is None and delta.reason == "the journaled edits do not replay onto HEAD"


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
