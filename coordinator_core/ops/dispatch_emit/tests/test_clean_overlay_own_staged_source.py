"""The clean overlay measures a run's own staged test together with the run's own staged edit to the tracked source it imports."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runStagedSource"
SOURCE = "t/headless_mod.py"
TEST = "t/test_headless_terminal_releases.py"
PEER_SOURCE = "t/peer_mod.py"
_TEST_SRC = "from headless_mod import RELEASED\n\n\ndef test_released():\n    assert RELEASED is True\n"


def _world(tmp_path, *, declared):
    """HEAD holds the old source; the index holds the run's edited source and its new test; a peer's tracked file is dirty."""
    root, _ = _repo(tmp_path)
    _write(root, SOURCE, "RELEASED = False\n")
    _write(root, PEER_SOURCE, "PEER = 1\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, SOURCE, "RELEASED = True\n")
    _write(root, TEST, _TEST_SRC)
    _write(root, PEER_SOURCE, "PEER = 2\n")
    _git(root, "add", "--", SOURCE, TEST)
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(declared)}), encoding="utf-8")
    return root, head


def test_an_own_test_of_an_own_staged_source_edit_measures_green_with_the_edit(tmp_path):
    root, head = _world(tmp_path, declared=[SOURCE, TEST])

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict == "green", out


def test_an_own_test_whose_source_edit_is_undeclared_but_imported_still_measures_green(tmp_path):
    root, head = _world(tmp_path, declared=[TEST])

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict == "green", out


def test_a_peer_dirty_tracked_file_is_never_seeded_by_the_sibling_matcher(tmp_path):
    root, head = _world(tmp_path, declared=[SOURCE, TEST])

    paths, _ = cov.own_dirty_tracked_writes(root, RUN, head)

    assert PEER_SOURCE not in paths


def _unstaged_world(tmp_path, *, declared):
    """HEAD holds the old source; the worktree holds the run's edited source and new test with nothing staged."""
    root, head = _world(tmp_path, declared=declared)
    _git(root, "reset", "-q")
    return root, head


@pytest.mark.parametrize("declared", [[SOURCE, TEST], [TEST]], ids=["declared", "undeclared"])
def test_an_own_test_of_an_own_unstaged_source_edit_measures_green_with_the_edit(tmp_path, declared):
    root, head = _unstaged_world(tmp_path, declared=declared)
    assert _git(root, "diff", "--cached", "--name-only").strip() == ""

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict == "green", out


def test_an_own_test_with_the_source_edit_reverted_is_red_so_the_green_above_is_the_edit(tmp_path):
    root, head = _unstaged_world(tmp_path, declared=[SOURCE, TEST])
    _write(root, SOURCE, "RELEASED = False\n")

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict != "green", out


SHARED = "t/shared_mod.py"
SHARED_TEST = "t/test_shared_mod.py"
_HEAD_LINES = [f"V{i:02d} = {i}\n" for i in range(1, 21)]
_OWN_LINES = [*_HEAD_LINES[:1], "V02 = 'own'\n", *_HEAD_LINES[2:]]
_BOTH_LINES = [*_OWN_LINES[:17], "V18 = 'peer'\n", *_OWN_LINES[18:]]


def test_an_own_test_of_an_own_hunk_in_a_file_a_peer_also_edits_measures_green_with_the_own_hunk(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import peer_hunk_gate, review_edits, run_write_prints

    root, _ = _repo(tmp_path)
    _write(root, SHARED, "".join(_HEAD_LINES))
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    head_blob = _git(root, "rev-parse", f"HEAD:{SHARED}").strip()
    manifest.write_text(
        json.dumps({"write_baseline": {SHARED: head_blob}, "review_declared_paths": [SHARED, SHARED_TEST]}), encoding="utf-8",
    )
    _write(root, SHARED, "".join(_OWN_LINES))
    run_write_prints.record(root, RUN, [SHARED])
    _write(root, SHARED, "".join(_BOTH_LINES))
    _write(root, SHARED_TEST, "from shared_mod import V02\n\n\ndef test_own():\n    assert V02 == 'own'\n")
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {SHARED: "peer-run"})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])

    out = cov.verify(root, RUN, head, [SHARED_TEST], touched=[SHARED_TEST])

    assert out.verdict == "green", out


PARENT = "t/ledger_schema.py"
CHILD = "t/ledger_child.py"
DEP_TEST = "t/test_ledger_child.py"


def _dependency_world(tmp_path, *, declared):
    """The test imports `ledger_child`, which reads a field only the run's edited parent module defines."""
    root, _ = _repo(tmp_path)
    _write(root, PARENT, "FIELDS = ('a',)\n")
    _write(root, CHILD, "from ledger_schema import FIELDS\n\n\ndef has_photo():\n    return 'photo_ledger' in FIELDS\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, PARENT, "FIELDS = ('a', 'photo_ledger')\n")
    _write(root, DEP_TEST, "from ledger_child import has_photo\n\n\ndef test_photo():\n    assert has_photo()\n")
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(declared)}), encoding="utf-8")
    return root, head


def test_a_declared_parent_source_the_measured_test_reaches_through_an_unedited_module_is_seeded(tmp_path):
    root, head = _dependency_world(tmp_path, declared=[PARENT, DEP_TEST])

    out = cov.verify(root, RUN, head, [DEP_TEST], touched=[DEP_TEST])

    assert out.verdict == "green", out


def test_an_unedited_parent_the_run_never_declares_is_not_invented_into_green(tmp_path):
    root, head = _dependency_world(tmp_path, declared=[DEP_TEST])
    _write(root, PARENT, "FIELDS = ('a',)\n")

    out = cov.verify(root, RUN, head, [DEP_TEST], touched=[DEP_TEST])

    assert out.verdict != "green", out
