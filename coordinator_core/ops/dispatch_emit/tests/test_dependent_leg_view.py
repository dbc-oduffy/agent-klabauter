"""What a dependent leg reads after `inherited_done_verify.verify`: the predecessor row's bytes, or the row reopened."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, inherited_done_verify as idv, kept_work, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_inherited_done_verify import (
    NEW,
    OLD,
    PARENT,
    RUN,
    _commit,
    _evict,
    _returns,
    _run,
    repo,  # noqa: F401  (fixture)
)


def test_dependent_leg_reads_the_predecessor_bytes_after_verify(repo: Path) -> None:  # noqa: F811
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    blob = _evict(repo, pred, "a.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    assert idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]}) == {"C2": "rematerialised"}

    assert kept_work.blob_sha((repo / "a.py").read_bytes()) == blob


def test_a_row_that_cannot_be_restored_is_reopened_not_counted_done(repo: Path) -> None:  # noqa: F811
    _commit(repo, {"a.py": OLD})
    pred = _run(repo, PARENT, owned=("a.py",))
    blob = _evict(repo, pred, "a.py", NEW)
    (repo / "a.py").write_bytes(OLD)
    (pred / halt_tree_evict.BLOBS_DIR / blob).unlink()
    succ = _run(repo, RUN, resumed_from=PARENT)
    _returns(succ, "C2")

    got = idv.verify(repo, RUN, PARENT, ["C2"], {"C2": ["a.py"]})

    assert got == {"C2": "reopened"}
    assert "C2" not in row_returns.read(record_dir(repo, RUN))
    assert (repo / "a.py").read_bytes() == OLD
