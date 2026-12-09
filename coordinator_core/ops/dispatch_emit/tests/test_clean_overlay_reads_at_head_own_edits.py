"""A path the run edited (own-edits journal) reaches the clean mirror as the run's bytes even when no declared write names it."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runReadsAtHead"
READ_PATH = "t/engine_symbols.py"
TEST = "t/test_engine_symbols.py"
HEAD_BYTES = b"VALUE = 1\n"
RUN_BYTES = "VALUE = 2\n"


def _world(tmp_path, *, journaled):
    root, _ = _repo(tmp_path)
    _write(root, READ_PATH, HEAD_BYTES.decode())
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    _write(root, READ_PATH, RUN_BYTES)
    _write(root, TEST, "from engine_symbols import VALUE\n\n\ndef test_value():\n    assert VALUE == 2\n")
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": [TEST]}), encoding="utf-8")
    if journaled:
        own_edit_journal.append(record_dir(root, RUN), READ_PATH, "write", "", RUN_BYTES, run_id=RUN, agent_id="exec")
    return root


def test_a_journaled_read_path_is_mirrored_with_the_run_s_bytes(tmp_path):
    root = _world(tmp_path, journaled=True)

    paths, overrides = cov.own_delta(root, RUN, [READ_PATH, TEST])

    assert READ_PATH in paths
    assert overrides.get(READ_PATH) != HEAD_BYTES


def test_an_unjournaled_dirty_read_path_still_overlays_head(tmp_path):
    root = _world(tmp_path, journaled=False)

    _, overrides = cov.own_delta(root, RUN, [READ_PATH, TEST])

    assert overrides[READ_PATH] == HEAD_BYTES


def _dest_with(tmp_path, data):
    dest = tmp_path / "dest"
    (dest / READ_PATH).parent.mkdir(parents=True)
    (dest / READ_PATH).write_bytes(data)
    (dest / TEST).write_bytes(b"")
    return dest


def test_a_journaled_read_path_the_mirror_holds_at_head_is_own_delta_missing(tmp_path):
    root = _world(tmp_path, journaled=True)

    gone = cov.own_paths_missing(root, _dest_with(tmp_path, HEAD_BYTES), RUN)

    assert gone == [READ_PATH]


def test_a_journaled_read_path_the_mirror_holds_as_the_run_s_bytes_is_not_missing(tmp_path):
    root = _world(tmp_path, journaled=True)

    assert cov.own_paths_missing(root, _dest_with(tmp_path, RUN_BYTES.encode()), RUN) == []


def test_an_unjournaled_read_path_at_head_in_the_mirror_is_not_named(tmp_path):
    root = _world(tmp_path, journaled=False)

    assert cov.own_paths_missing(root, _dest_with(tmp_path, HEAD_BYTES), RUN) == []


def test_the_journal_is_a_source_of_the_run_s_printed_writes(tmp_path):
    root = _world(tmp_path, journaled=True)

    assert READ_PATH in cov._printed_writes(root, RUN)
    assert READ_PATH not in cov._printed_writes(root, "someOtherRun")
