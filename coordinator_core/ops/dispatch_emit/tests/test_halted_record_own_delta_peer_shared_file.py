"""A halted run's withheld own-delta for a file a peer also edited: base-diff subtracts claimed peer hunks."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, halted_record_commit, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_withhold_own_delta import (  # noqa: F401
    RECORD,
    RUN,
    SHARED,
    _blob,
    _halted_run,
    _journal,
    _put,
    _record_base_at_head,
    _record_directly,
    _recorded,
    _text,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER = "ask-20261015T000007-dddddd"


def _peer_claims(root, monkeypatch, old: str, new: str) -> None:
    """A live peer run journals ``old`` -> ``new`` on SHARED, so its hunk is a recorded claim."""
    rdir = record_dir(root, PEER)
    _put(root, f"{RECORD_DIR_ROOT}/{PEER}/manifest.json", json.dumps({"rows": []}).encode("utf-8"))
    own_edit_journal.append(rdir, SHARED, "edit", old, new)
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (PEER,) if path == SHARED else ()
    )
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})


def _record_declared(root) -> None:
    """Record SHARED as one of the run's declared writes, as the halt commit does."""
    halted_record_commit._record_withheld_own_delta(
        root, RECORD, {SHARED: "halt-record-only"}, [], RUN, declared=[SHARED],
    )


def _halted_with_base(root, tree: bytes) -> None:
    _halted_run(root, pre=_text({}), tree=tree)
    _record_base_at_head(root)


def test_a_claimed_peer_hunk_in_the_same_file_is_subtracted_by_the_base_diff(repo, monkeypatch) -> None:
    _halted_with_base(repo, _text({2: "OWN", 8: "PEERTEXT"}))
    _peer_claims(repo, monkeypatch, "line8", "PEERTEXT")

    _record_declared(repo)

    doc = _recorded(repo)
    assert "unlandable" not in doc
    image = _blob(repo, doc["paths"][SHARED]["blob"])
    assert image == _text({2: "OWN"})
    assert b"PEERTEXT" not in image
    assert (repo / SHARED).read_bytes() == _text({2: "OWN", 8: "PEERTEXT"})


def test_a_peer_hunk_overlapping_the_runs_own_block_stays_unlandable(repo, monkeypatch) -> None:
    _halted_with_base(repo, _text({2: "OWN", 3: "PEERTEXT"}))
    _peer_claims(repo, monkeypatch, "line3", "PEERTEXT")

    _record_directly(repo)

    doc = _recorded(repo)
    assert doc["unlandable"] == [SHARED]
    assert SHARED not in doc["paths"]


def test_an_unclaimed_peer_hunk_never_rides_a_journaled_own_image(repo, monkeypatch) -> None:
    _halted_with_base(repo, _text({2: "OWN", 8: "STRAY"}))
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    _journal(repo, ("line2", "OWN"))

    _record_directly(repo)

    doc = _recorded(repo)
    image = _blob(repo, doc["paths"][SHARED]["blob"])
    assert image == _text({2: "OWN"})
    assert b"STRAY" not in image


def test_a_run_with_no_resolvable_base_gets_no_base_diff_image(repo, monkeypatch) -> None:
    _halted_run(repo, pre=_text({}), tree=_text({2: "OWN", 8: "PEERTEXT"}))
    _peer_claims(repo, monkeypatch, "line8", "PEERTEXT")

    _record_directly(repo)

    doc = _recorded(repo)
    assert doc["unlandable"] == [SHARED]
    assert SHARED not in doc["paths"]
