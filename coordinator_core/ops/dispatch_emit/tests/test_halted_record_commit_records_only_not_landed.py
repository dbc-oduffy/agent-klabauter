"""A halt-record commit whose tree lacks a declared code write of the run is answered not-landed.

The run declares ``done.py`` (a finished chunk's write); the provenance gate withholds it, so the commit
holds the records only. The reply is ``committed`` false (the records commit rides under ``halt_commit``),
``ok``/``landed`` false and names the missing path; a run declaring no code write, and a declared
deletion that landed, stay landed.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run_halt
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.grind_commit_contract import ALREADY_LANDED_KEY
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


def _records_only_scene(root) -> None:
    _write_record(root, RUN)
    (root / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(root, [("C1", ["done.py"])], {"C1": "DONE: C1\n"})


def test_records_only_commit_is_not_landed_and_names_the_missing_write(repo):
    _records_only_scene(repo)

    out = _call(repo, LEDGER, **PASSING)

    assert out["committed"] is False and out["sha"] is None, out
    assert out["ok"] is False and out["landed"] is False, out
    assert out["missing_code_writes"] == ["done.py"], out
    assert "done.py" in out["error"], out
    halt = out["halt_commit"]
    assert halt["committed"] is True and isinstance(halt["sha"], str), out
    assert "done.py" not in _git(["show", "--name-only", "--format=", halt["sha"]], repo)
    assert "_declared_code_writes" not in out


def test_halt_declaring_no_code_write_still_reports_landed(repo):
    _write_record(repo, RUN)

    out = _call(repo, LEDGER, **PASSING)

    assert out["committed"] is True, out
    assert "ok" not in out and "landed" not in out and "missing_code_writes" not in out, out
    assert not out.get("error"), out
    assert "_declared_code_writes" not in out


def test_a_declared_deletion_that_landed_is_not_missing(repo):
    _write_record(repo, RUN)
    (repo / "product.py").unlink()
    _marker_script(repo, [("C1", ["product.py"])], {"C1": "DONE: C1\n"})

    out = _call(repo, LEDGER, **PASSING)

    assert out["committed"] is True, out
    assert "missing_code_writes" not in out and not out.get("error"), out


def test_land_run_halt_land_answers_not_landed_too(repo):
    # This route drops ignored records, so the records must be committable for it to commit at all.
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    _records_only_scene(repo)

    out = land_run_halt.land(repo, repo, {
        "script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: LEDGER, **PASSING,
    })

    assert out["committed"] is False and out["sha"] is None, out
    assert out["ok"] is False and out["landed"] is False, out
    assert out["missing_code_writes"] == ["done.py"], out
    assert out["halt_commit"]["committed"] is True, out
    assert "_declared_code_writes" not in out


def test_already_landed_answer_follows_the_same_rule(repo):
    (repo / "later.py").write_text("l = 1\n", encoding="utf-8")
    sha = _git(["rev-parse", "HEAD"], repo).strip()
    answer = {"committed": True, "sha": sha, ALREADY_LANDED_KEY: True, "paths": []}

    out = land_run_halt.not_landed_reply(repo, answer, ["later.py"])

    assert out["ok"] is False and out["missing_code_writes"] == ["later.py"], out
    assert out["committed"] is False and out["halt_commit"]["sha"] == sha, out
    assert ALREADY_LANDED_KEY not in out

    _git(["add", "later.py"], repo)
    _git(["commit", "-q", "-m", "hand land"], repo)
    assert land_run_halt.not_landed_reply(repo, dict(answer), ["later.py"]) == answer
    assert land_run_halt.not_landed_reply(repo, dict(answer), []) == answer


def test_unreadable_tree_proves_nothing_and_stays_quiet(repo, tmp_path):
    (repo / "done.py").write_text("d = 1\n", encoding="utf-8")

    assert land_run_halt.missing_code_writes(repo, "0" * 40, ["done.py"]) == []
    reply = {"committed": True, "sha": "0" * 40}
    assert land_run_halt.not_landed_reply(repo, reply, ["done.py"]) == reply
