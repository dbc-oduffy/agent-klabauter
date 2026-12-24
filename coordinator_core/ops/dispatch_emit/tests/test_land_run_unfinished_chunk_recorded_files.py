"""dispatch.land_run keeps the files of an unfinished chunk out of the commit although the run recorded writing them:
the write record alone never adds a path that only an unfinished chunk declares."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests import test_ask_run_product_commit as base
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_recovery_withheld import _chunks

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_MET = {"items": [{"id": "R1", "status": "met", "wired": True, "met_by": "a.py"}]}


def _land(repo) -> dict:  # noqa: F811
    out = base._call(repo, ledger_verdict=_MET, incomplete_chunks=["C2"])
    assert out["committed"] is True, out
    return out


def test_a_recorded_file_of_an_unfinished_chunk_stays_out_and_is_named(repo):  # noqa: F811
    journaled_write(repo, base.RUN, "b.py", "b\n")
    _chunks(repo, {"C1": ["a.py"], "C2": ["b.py"]})

    out = _land(repo)

    names = base._names(repo, out["sha"])
    assert "a.py" in names and "b.py" not in names
    assert "C2" in out["left_out"]["b.py"]
    assert (repo / "b.py").read_text(encoding="utf-8") == "b\n"


def test_a_file_a_finished_chunk_also_declares_lands(repo):  # noqa: F811
    journaled_write(repo, base.RUN, "b.py", "b\n")
    _chunks(repo, {"C1": ["a.py", "b.py"], "C2": ["b.py"]})

    assert {"a.py", "b.py"} <= base._names(repo, _land(repo)["sha"])


def test_a_recorded_file_only_the_plan_row_of_a_held_chunk_names_stays_out(repo):  # noqa: F811
    plan = repo / base.PLAN
    text = plan.read_text(encoding="utf-8")
    row = "- id: C2\n  title: t2\n  disposition: open\n  writes: [b.py, extra.py]\n  body: |\n    b\n```\n"
    assert text.endswith("    b\n```\n")
    plan.write_text(text[: -len("```\n")] + row, encoding="utf-8", newline="\n")
    journaled_write(repo, base.RUN, "b.py", "b\n")
    journaled_write(repo, base.RUN, "extra.py", "e\n")
    _chunks(repo, {"C1": ["a.py"], "C2": ["b.py"]})

    out = base._call(
        repo, ledger_verdict=_MET, incomplete_chunks=["C2"], held=[{"chunk": "C2", "reason": "waits for the PM"}],
    )

    assert out["committed"] is True, out
    names = base._names(repo, out["sha"])
    assert "a.py" in names and not {"b.py", "extra.py"} & names
