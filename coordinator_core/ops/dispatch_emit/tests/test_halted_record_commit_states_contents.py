"""A terminal_commit halt states what it holds: `holds`, `left_out` and `rows_left` in the reply, and the same
`Holds:`/`Left-Out:`/`Row-Left:` lines and title suffix in the commit.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_halted_record_commit_states_contents.py -q
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _git,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _scene(root) -> None:
    _write_record(root, RUN)
    (root / "done.py").write_text("d = 1\n", encoding="utf-8")
    (root / "half.py").write_text("h = 1\n", encoding="utf-8")
    _marker_script(
        root, [("C1", ["done.py"]), ("C2", ["half.py"])], {"C1": "DONE: C1\n", "C2": "PARTIAL: C2\n"},
    )


def _halt_reply(out: dict) -> dict:
    return out.get("halt_commit") or out


def test_withheld_declared_code_is_named_in_reply_title_and_body(repo):
    _scene(repo)

    out = _call(repo, LEDGER, **PASSING)

    assert out["holds"] == "records", out
    assert set(out["left_out"]) == {"done.py", "half.py"}, out
    assert out["left_out"]["done.py"] == hrc.HALT_PRODUCT_REASON or out["left_out"]["done.py"]
    assert set(out["rows_left"]) == {"C1", "C2"}, out
    sha = _halt_reply(out)["sha"]
    message = _git(["log", "-1", "--format=%B", sha], repo)
    subject = message.splitlines()[0]
    assert subject.startswith(f"warp: record halted {RUN} run artifacts (records only; left out: done.py: ")
    assert ", +1 more)" in subject
    assert "Holds: records only" in message
    assert "Left-Out: done.py: " in message and "Left-Out: half.py: " in message
    assert "Row-Left: C2: " in message
    assert message.count("Halt-Reason:") == 1


def test_unfinished_row_without_a_withheld_path_reads_did_not_finish(repo):
    _write_record(repo, RUN)
    _marker_script(repo, [("C1", ["never.py"])], {"C1": "PARTIAL: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    assert out["rows_left"] == {"C1": "did not finish"}, out
    assert out["left_out"] == {}, out
    assert out["holds"] == "records", out


def test_nothing_left_out_keeps_the_title_and_says_records_only(repo):
    _write_record(repo, RUN)

    out = _call(repo, LEDGER, **PASSING)

    assert out["left_out"] == {} and out["rows_left"] == {}, out
    message = _git(["log", "-1", "--format=%B", out["sha"]], repo)
    assert message.splitlines()[0] == f"warp: record halted {RUN} run artifacts"
    assert "Holds: records only" in message and "Left-Out:" not in message


def test_nothing_to_commit_reply_carries_the_contents(repo):
    out = _call(repo)

    assert out.get("nothing_to_commit") or out.get("committed") is False, out
    assert out["holds"] == "records" and out["left_out"] == {} and out["rows_left"] == {}, out
