"""The reverify mirror carries every own declared write: a tracked module edit and an untracked test importing a new symbol from it."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runTrackedOverlaid"
TRACKED = "t/stage_mod.py"
TEST = "t/test_uses_new_symbol.py"
BASE_SRC = "def old():\n    return 1\n"
EDITED_SRC = BASE_SRC + "\n\ndef merge_branch():\n    return 'merged'\n"
_TEST_SRC = "from stage_mod import merge_branch\n\n\ndef test_symbol():\n    assert merge_branch() == 'merged'\n"


def _world(tmp_path):
    root, _ = _repo(tmp_path)
    _write(root, TRACKED, BASE_SRC)
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, TRACKED, EDITED_SRC)
    _write(root, TEST, _TEST_SRC)
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": [TRACKED, TEST]}), encoding="utf-8")
    return root, head


def _record_own_blob(root) -> str:
    """Park the run's edit as an evicted own blob and leave the worktree at HEAD's bytes."""
    home = cov.measured_rev_record_path(root, RUN).parent
    blob = blob_sha(EDITED_SRC.encode())
    (home / "withheld-blobs").mkdir(parents=True, exist_ok=True)
    (home / "withheld-blobs" / blob).write_bytes(EDITED_SRC.encode())
    (home / "evicted.json").write_text(json.dumps({TRACKED: {"blob": blob}}), encoding="utf-8")
    _write(root, TRACKED, BASE_SRC)
    return blob


def test_a_new_symbol_in_a_tracked_edit_reverifies_green_on_a_fresh_and_a_reused_mirror(tmp_path):
    root, head = _world(tmp_path)

    fresh = cov.verify(root, RUN, head, [TEST], touched=[TEST])
    reused = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert fresh.verdict == "green", fresh
    assert "1 passed" in fresh.detail
    assert reused.verdict == "green", reused
    assert "1 passed" in reused.detail


def test_an_own_edit_the_worktree_lost_is_reported_missing_never_run_as_a_red(tmp_path):
    root, head = _world(tmp_path)
    blob = _record_own_blob(root)
    cov.measured_rev_record_path(root, RUN).with_name("write_prints.json").write_text(
        json.dumps({TRACKED: blob}), encoding="utf-8"
    )

    paths, overrides = cov.own_dirty_tracked_writes(root, RUN, head)
    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert paths == [TRACKED] and overrides == {TRACKED: EDITED_SRC.encode()}
    assert (out.verdict, out.cause) == ("inconclusive", cov.CAUSE_OWN_DELTA_MISSING), out
    assert TRACKED in out.detail


def test_a_worktree_at_the_candidate_with_no_recorded_own_blob_names_nothing(tmp_path):
    root, head = _world(tmp_path)
    _write(root, TRACKED, BASE_SRC)

    assert cov.own_dirty_tracked_writes(root, RUN, head) == ([], {})


def test_a_mirror_that_holds_head_bytes_of_a_dirty_own_tracked_path_is_missing_it_without_a_write_print(tmp_path):
    root, _ = _world(tmp_path)
    dest = tmp_path / "mirror"
    (dest / "t").mkdir(parents=True)
    (dest / TRACKED).write_bytes(BASE_SRC.encode())
    (dest / TEST).write_bytes(_TEST_SRC.encode())

    assert cov.own_paths_missing(root, dest, RUN) == [TRACKED]

    (dest / TRACKED).write_bytes(EDITED_SRC.encode())

    assert cov.own_paths_missing(root, dest, RUN) == []


def test_a_tree_still_lacking_an_own_write_is_an_engine_fault_naming_the_path_never_a_red(tmp_path):
    root, head = _world(tmp_path)
    lost = "t/own_lost_module.py"
    cov.measured_rev_record_path(root, RUN).with_name("manifest.json").write_text(
        json.dumps({"review_declared_paths": [TRACKED, TEST, lost]}), encoding="utf-8"
    )

    out = cov.verify(root, RUN, head, [TEST], touched=[TEST])

    assert out.verdict == "inconclusive", out
    assert out.cause == cov.CAUSE_OWN_DELTA_MISSING
    assert lost in out.detail
