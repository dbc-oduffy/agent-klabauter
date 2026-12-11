"""A co-hosted file's review overlay carries the run's own journaled hunk and not the peer's (run b6a23c: HEAD's 2-arg `_subject`)."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runX"
PEER = "runY"
PATH = "t/cohosted.py"
HEAD_TEXT = "".join(f"line{n} = {n}\n" for n in range(1, 13))
OWN_HUNK = "line2 = 'own'\n"
PEER_HUNK = "line11 = 'peer'\n"
TREE_TEXT = HEAD_TEXT.replace("line2 = 2\n", OWN_HUNK).replace("line11 = 11\n", PEER_HUNK)
OWN_ONLY = HEAD_TEXT.replace("line2 = 2\n", OWN_HUNK)
NO_OWN_RECORD = {
    "lineage": set(), "recorded": set(), "logged": set(), "spans": [], "coarse": [], "first": {}, "shas": [],
    "unreadable": False, "readable": False,
}


def _world(tmp_path, monkeypatch, *, journaled: bool):
    root, _ = _repo(tmp_path)
    _write(root, PATH, HEAD_TEXT)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "cohosted")
    _write(root, PATH, TREE_TEXT)
    if journaled:
        own_edit_journal.append(record_dir(root, RUN), PATH, "edit", "line2 = 2\n", OWN_HUNK, run_id=RUN, agent_id="a1")
    head_keys, tree_keys = ohc._key(HEAD_TEXT.encode()), ohc._key(TREE_TEXT.encode())
    blocks = {
        (tuple(head_keys[i1:i2]), tuple(tree_keys[j1:j2])): PEER for _t, i1, i2, j1, j2 in ohc.split_opcodes(head_keys, tree_keys)
    }
    # The peer's whole-file print names both blocks; the run's own prints record neither.
    monkeypatch.setattr(cov, "_own_blocks_of", lambda *a, **k: dict(NO_OWN_RECORD))
    monkeypatch.setattr(ohc, "_peer_dirs", lambda *a, **k: {PEER: record_dir(root, PEER)})
    monkeypatch.setattr(ohc, "_peer_owners", lambda *a, **k: dict(blocks))
    monkeypatch.setattr(ohc, "_logged", lambda *a, **k: [])
    return root


def test_a_peer_print_naming_both_hunks_does_not_drop_the_runs_journaled_hunk(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, journaled=True)

    trimmed = cov._peer_trimmed(root, RUN, PATH, HEAD_TEXT.encode(), TREE_TEXT.encode())

    assert trimmed == OWN_ONLY.encode()
    assert OWN_HUNK.encode() in trimmed and PEER_HUNK.encode() not in trimmed


def test_a_path_the_journal_does_not_claim_still_loses_the_peers_blocks(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, journaled=False)

    trimmed = cov._peer_trimmed(root, RUN, PATH, HEAD_TEXT.encode(), TREE_TEXT.encode())

    assert trimmed == HEAD_TEXT.encode()


def test_the_overlay_override_for_a_cohosted_file_is_the_runs_own_image(tmp_path, monkeypatch):
    root = _world(tmp_path, monkeypatch, journaled=True)

    got = cov._peer_trimmed_overrides(root, RUN, {PATH: HEAD_TEXT.encode()}, [PATH])

    assert got == {PATH: OWN_ONLY.encode()}
