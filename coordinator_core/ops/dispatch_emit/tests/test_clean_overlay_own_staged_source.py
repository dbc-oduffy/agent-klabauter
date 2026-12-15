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
