"""An XS run (a sizing with no plan) has one row, X1: every row-keyed `workflow.revise` verb accepts it, a
non-X1 id is still refused where the verb checks membership, and an XS stage honours a `writes` key."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import in_run_widen, run_add_writes
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

RUN = "ask-20261219T000000-abc123"
SIZING_REL = "state/sizings/2026-12-19-xs-row-keyed.yaml"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"
WITNESS = "em-session-1"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )


@pytest.fixture(autouse=True)
def _witnessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: WITNESS)
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {})


def _write_sizing(root: Path) -> None:
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}], "writes": [INSIDE],
    }
    (root / SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8", newline="\n")


@pytest.fixture
def xs(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for rel in (INSIDE, OUTSIDE):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("V = 1\n", encoding="utf-8", newline="\n")
    _write_sizing(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING_REL, ask_text="a raw ask")
    return root


def _call(root: Path, **params) -> dict:
    return rl._handler({"run_id": RUN, **params}, repo_root=root)


def test_add_writes_naming_x1_is_accepted_and_recorded(xs: Path) -> None:
    reply = _call(xs, add_writes=[{"chunk": "X1", "path": OUTSIDE, "reason": "EM revise: reuse"}])
    assert reply.get("ok") is True, reply
    d = rl.run_dir(xs, RUN)
    assert OUTSIDE in in_run_widen.widened_paths(d)
    assert run_add_writes.read([d]) == [OUTSIDE]


def test_add_writes_naming_another_id_is_refused_with_nothing_written(xs: Path) -> None:
    reply = _call(xs, add_writes=[{"chunk": "C1", "path": OUTSIDE, "reason": "r"}])
    assert "not a row of the run's plan spine" in reply["error"], reply
    d = rl.run_dir(xs, RUN)
    assert in_run_widen.widened_paths(d) == [] and run_add_writes.read([d]) == []


def test_widen_row_naming_x1_is_accepted(xs: Path) -> None:
    reply = _call(xs, widen_row=[{"chunk": "X1", "path": OUTSIDE, "reason": "EM revise: reuse"}])
    assert reply.get("ok") is True, reply


def test_order_rows_naming_x1_is_accepted_and_another_id_refused(xs: Path) -> None:
    reply = _call(xs, order_rows=["X1"])
    assert reply.get("ok") is True and reply["order_rows"] == ["X1"], reply
    refused = _call(xs, order_rows=["C1"])
    assert "not a row of the run's plan spine" in refused["error"], refused


def test_credit_chunks_and_park_rows_naming_x1_are_accepted(xs: Path) -> None:
    credit = _call(xs, credit_chunks=[{"chunk": "X1", "evidence": "tests pass"}])
    assert credit.get("ok") is True, credit
    park = _call(xs, park_rows=[{"row": "X1", "reason": "hold"}])
    assert park.get("ok") is True, park


def test_retract_row_is_accepted_on_an_xs_run(xs: Path) -> None:
    row = _call(xs, verbatim="also add a changelog entry")["item"]
    out = _call(xs, retract_row={"row_id": row, "reason": "duplicate"})
    assert out.get("ok") is True and out["retracted_row"] == {"run_id": RUN, "row_id": row}, out


def test_a_note_naming_x1_is_honourable_and_x2_is_not(xs: Path) -> None:
    assert _call(xs, note="X1 stays as is").get("ok") is True
    refused = _call(xs, note="move the work into X2")
    assert "revise-note-unhonourable" in refused["error"], refused


def test_an_xs_stage_carrying_a_writes_key_stages_with_that_write_set(tmp_path: Path) -> None:
    _write_sizing(tmp_path)
    write_run_scripts(tmp_path, "r1")
    m = stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=[INSIDE, OUTSIDE])
    assert [r.id for r in m.rows] == ["X1"]
    assert set(m.rows[0].writes) == {INSIDE, OUTSIDE, "pkg/test_inside.py"}
