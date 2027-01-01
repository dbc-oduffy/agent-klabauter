"""dispatch.land_run on a halted run whose code commit failed but whose records commit landed answers
``committed`` false; the records commit rides under ``halt_commit``."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _git,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _records_committable(repo):
    # The halt `land` route drops ignored records, so the records must be committable for it to commit.
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")


def _params(**extra) -> dict:
    return {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: LEDGER, **PASSING, **extra}


def test_land_run_entry_reports_committed_false_when_only_records_landed(repo):
    _write_record(repo, RUN)
    (repo / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(repo, [("C1", ["done.py"])], {"C1": "DONE: C1\n"})

    out = land_run._handler(_params(), repo_root=repo / ".git")

    assert out["committed"] is False and out["sha"] is None, out
    assert out["ok"] is False and out["landed"] is False, out
    assert out["missing_code_writes"] == ["done.py"], out
    halt = out["halt_commit"]
    assert halt["committed"] is True and isinstance(halt["sha"], str), out
    assert "done.py" not in _git(["show", "--name-only", "--format=", halt["sha"]], repo)


def test_land_run_entry_keeps_committed_true_when_no_code_write_is_declared(repo):
    _write_record(repo, RUN)

    out = land_run._handler(_params(), repo_root=repo / ".git")

    assert out["committed"] is True and isinstance(out["sha"], str), out
    assert "halt_commit" not in out and "missing_code_writes" not in out, out
