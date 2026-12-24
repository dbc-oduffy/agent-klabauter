"""A halt landing's receipt names the step that spent the time.

Each case runs `dispatch.land_run` with `params.halted_by` and burns fake thread CPU at the entry of one
step. The next reserved check refuses, and both the reply's `overrun.step` (from `spent_by`) and the
costliest leg of `land-legs.json` must be that step's mark.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import land_integrity_leg_profile as prof
from coordinator_core.git import commit as git_commit
from coordinator_core.ops.dispatch_emit import (
    halt_landed_closure,
    halt_record_pathspec,
    halt_tree_evict,
    halted_record_commit,
    halted_record_eviction,
    halted_run,
    halted_withheld_index,
    land_deadline,
    land_run_halt,
    own_hunk_candidate,
)
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, record_dir
from coordinator_core.warm.entry_seam import reentrant_dispatch

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

BURN_SECS = 100.0
LAND = "land_run_halt._land."
EVICT = "halted_record_eviction."

# (leg, module, attribute): the step's entry point, patched to burn on its first call.
LAND_STEPS = [
    (LAND + "marker_write", halted_run, "write_halt_marker"),
    (LAND + "artifact_probe", land_run_halt, "_done_owners"),
    (LAND + "own_set", land_run_halt, "own_set_landing"),
    (LAND + "close_landing", halt_landed_closure, "close_landing"),
    (LAND + "rows", land_run_halt, "_row_paths"),
    (LAND + "whole_rows", land_run_halt, "_close_whole_rows"),
    (LAND + "run_written", halted_record_commit, "_run_written"),
    (LAND + "own_delta", halted_record_commit, "_record_withheld_own_delta"),
    (LAND + "eviction", halted_record_eviction, "plan_tree_eviction"),
    (LAND + "pathspec", halt_record_pathspec, "run_record_pathspec"),
]
EVICTION_STEPS = [
    (EVICT + "recorded_blobs", halted_record_eviction, "recorded_blobs"),
    (EVICT + "close_over", own_hunk_candidate, "close_over"),
    (EVICT + "withhold_tests", halted_record_eviction, "withhold_tests_of_withheld_product"),
]


@pytest.fixture(autouse=True)
def _session_env(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", prof.SESSION)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def _record_one_own_blob(root: Path, run_id: str) -> None:
    """Make one own path landable (its recorded blob equals its bytes) so eviction reaches `close_over`."""
    rel = prof.OWN_PATHS[0]
    target = record_dir(root, run_id) / halt_tree_evict.EVICTED_FILE
    blob = git_commit.checkin_blob_sha(root, rel)
    target.write_text(json.dumps({rel: {"blob": blob, "head": None}}), encoding="utf-8")


def _land_burning(tmp_path: Path, monkeypatch, leg: str, module, attr: str, *, unstarted: bool):
    with fixture_settings_home(tmp_path):
        root, run_id, params = prof.build_fixture(tmp_path, 4, touched_share=1.0)
        if unstarted:
            params[HALTED_RECORD_PARAM] = {"halted": "dependents_unstarted"}
            _record_one_own_blob(root, run_id)
        burned = [0.0]
        real = getattr(module, attr)

        def burning(*args, **kwargs):
            if not burned[0]:
                burned[0] = BURN_SECS
            return real(*args, **kwargs)

        monkeypatch.setattr(module, attr, burning)
        monkeypatch.setattr(land_deadline, "_cpu", lambda: time.thread_time() + burned[0])
        halted_withheld_index.forget_fresh()
        reply = reentrant_dispatch("dispatch.land_run", dict(params), repo_root=root / ".git")
        assert burned[0], f"{attr} never ran, so {leg} was not exercised: {reply}"
        doc = json.loads((record_dir(root, run_id) / "land-legs.json").read_text(encoding="utf-8"))
        return reply, doc


def _assert_names(leg: str, reply: dict, doc: dict) -> None:
    assert reply.get("refused") == land_deadline.REFUSED, reply
    assert reply["overrun"]["step"] == leg, (reply["overrun"], doc["legs"])
    costliest = max(doc["legs"], key=lambda e: e["process_time_ms"])
    assert costliest["leg"] == leg, doc["legs"]


@pytest.mark.parametrize("leg,module,attr", LAND_STEPS, ids=[s[0].rpartition(".")[2] for s in LAND_STEPS])
def test_a_land_step_that_overruns_is_named(tmp_path, monkeypatch, leg, module, attr):
    _assert_names(leg, *_land_burning(tmp_path, monkeypatch, leg, module, attr, unstarted=False))


@pytest.mark.parametrize("leg,module,attr", EVICTION_STEPS, ids=[s[0].rpartition(".")[2] for s in EVICTION_STEPS])
def test_an_eviction_step_that_overruns_is_named(tmp_path, monkeypatch, leg, module, attr):
    _assert_names(leg, *_land_burning(tmp_path, monkeypatch, leg, module, attr, unstarted=True))
