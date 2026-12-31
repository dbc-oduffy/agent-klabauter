"""The halt-records commit stages record paths only: dirty product files in the tree are never in it."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _dirty_elsewhere,
    _git,
    _marker_script,
    _write_record,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import records_commit_sha

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.mark.parametrize(
    "path",
    [
        "state/warp/ask-1/halted.json",
        "state/sizings/2026-12/x.yaml",
        "state/handoffs/2026-12/h.md",
        "docs/plans/2026-12/p.md",
        "docs/delivery/2026-12/d.md",
        "state\\warp\\ask-1\\ask.md",
    ],
)
def test_record_paths_are_stageable(path: str) -> None:
    assert hrc.is_halt_record_path(path) is True


@pytest.mark.parametrize(
    "path",
    ["coordinator_core/ops/dispatch_emit/clean_overlay_verify.py", "product.py", "docs/guide.md", "tests/test_x.py"],
)
def test_product_paths_are_refused(path: str) -> None:
    assert hrc.is_halt_record_path(path) is False


def test_a_halt_commit_with_dirty_product_files_stages_none_of_them(repo):
    _write_record(repo, RUN)
    dirty = _dirty_elsewhere(repo)
    (repo / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(repo, [("C1", ["done.py", "product.py"])], {"C1": "DONE: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    sha = records_commit_sha(out)
    names = set(_git(["show", "--name-only", "--format=", sha], repo).split())
    assert not names & {"done.py", "product.py", "docs/guide.md"}, names
    assert all(hrc.is_halt_record_path(n) for n in names), names
    assert "product.py" in dirty and (repo / "product.py").read_text(encoding="utf-8") == "x = 2000\n"
