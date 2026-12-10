"""A shared path the run edited more than once, one edit over another's text, lands as HEAD plus only the run's own
journaled edits: the superseded middle edit does not make the path `unlandable` (the 02891a shape)."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, own_edit_journal
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    RECORD,
    RUN,
    SHARED,
    _blob,
    _halted_run,
    _put,
    _recorded,
    _record_directly,
    _text,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _edits(root, *entries) -> None:
    for old, new in entries:
        own_edit_journal.append(root / RECORD, SHARED, "edit", old, new)


def test_a_superseded_middle_edit_replays_and_the_path_lands_with_only_the_runs_hunks(repo) -> None:
    # The run rewrote line8 to MID, then to OWN; a peer holds line2. MID is not in the worktree, yet OWN's old text is MID.
    _halted_run(repo, pre=_text({}), tree=_text({2: "PEER", 8: "OWN"}))
    _edits(repo, ("line8", "MID"), ("MID", "OWN"))

    _record_directly(repo)

    doc = _recorded(repo)
    assert SHARED not in doc.get("unlandable", [])
    assert _blob(repo, doc["paths"][SHARED]["blob"]) == _text({8: "OWN"})


def test_a_reverted_edit_is_still_left_out_of_the_replay(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    _edits(repo, ("line8", "OWN"), ("line3", "REJECTED"))

    _record_directly(repo)

    assert _blob(repo, _recorded(repo)["paths"][SHARED]["blob"]) == _text({8: "OWN"})


def test_a_path_whose_journal_does_not_apply_onto_head_stays_unlandable(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    _edits(repo, ("never-in-head", "OWN"))

    _record_directly(repo)

    assert _recorded(repo).get("unlandable") == [SHARED]
    assert SHARED not in _recorded(repo).get("paths", {})


def test_a_path_the_run_cannot_attribute_stays_excluded(repo) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({8: "OWN"}))
    other = "src/peer_only.py"
    _put(repo, other, b"peer\n")
    paths: list = []
    halted_record_commit._record_withheld_own_delta(
        repo, RECORD, {SHARED: "halt-record-only", other: "halt-record-only"}, paths, RUN
    )
    assert other in _recorded(repo)["excluded"]
    assert other not in _recorded(repo).get("paths", {})
