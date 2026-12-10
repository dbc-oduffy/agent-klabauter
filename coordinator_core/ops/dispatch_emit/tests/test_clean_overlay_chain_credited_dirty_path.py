"""A refired run whose workers write nothing: a path only its predecessor chain credits, dirty in the tree at the
chain's recorded blob, is overlaid from the tree's bytes; a path credited to the run whose delta is absent still raises."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, kept_work
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git
from coordinator_core.ops.dispatch_emit.tests.test_refire_predecessor_delta_is_own import (  # noqa: F401
    HEAD_MOD, MOD, PRED, REFIRE, TEST, _isolated_system_temp, _put, chain,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _credit_chain(root) -> None:
    kept_work.write(
        ask_stage.record_dir(root, PRED), {}, None,
        post_checkpoint={MOD: kept_work.blob_sha((root / MOD).read_bytes())},
    )


def test_a_chain_credited_dirty_path_is_overlaid_from_the_tree_not_refused(chain):
    _credit_chain(chain)
    head = _git(["rev-parse", "HEAD"], chain).strip()

    paths, _ = cov.own_dirty_tracked_writes(chain, REFIRE, head)
    assert MOD in paths
    cov._check_overlay_imports(chain, [TEST, *paths], run_id=REFIRE)


def test_a_path_credited_to_the_run_whose_delta_is_absent_still_raises(chain, monkeypatch):
    _put(chain, MOD, HEAD_MOD + "# no delta\n")
    monkeypatch.setattr(cov, "_own_write_set", lambda *_a, **_k: frozenset({MOD}))

    with pytest.raises(cov.OwnDeltaMissing):
        cov._check_overlay_imports(chain, [TEST], run_id=REFIRE)
