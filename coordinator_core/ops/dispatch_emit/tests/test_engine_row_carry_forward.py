"""An engine-created DONE row carries forward a re-stage; a refire resumes the same run id; a minted successor inherits its predecessor."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, halt_refire, halted_run, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import repo  # noqa: F401

PRIOR = "ask-20261015T000000-aaaaaa"
NEXT = "ask-20261015T000001-bbbbbb"
ENGINE_BODY = "Engine-written by workflow.revise on run X to widen its footprint.\n"


def _record(root: Path, run_id: str, **run) -> Path:
    home = record_dir(root, run_id)
    home.mkdir(parents=True, exist_ok=True)
    (home / "run.json").write_text(json.dumps(run), encoding="utf-8")
    return home


def _return(home: Path, row: str, text: str) -> None:
    (home / "returns.json").write_text(
        json.dumps({row: {"text": text, "sha256": row_returns.digest(text)}}), encoding="utf-8"
    )


@pytest.fixture
def world(tmp_path: Path):
    prior = _record(tmp_path, PRIOR)
    _return(prior, "scope-1", "DONE: scope-1\nmoved engine_symbols.py")
    nxt = _record(tmp_path, NEXT, resumed_from=PRIOR)
    return tmp_path, prior, nxt


def _reasons(root: Path, record: Path, raw: dict):
    return ask_stage._unstaged_row_reasons(
        root=root, ran_premises={}, raw_by_id=raw, parse_exclusions=[], staged=set(), reported=set(),
        resume_snap=SimpleNamespace(reasons={}, kept_run=PRIOR), plan_posix="docs/plans/p.md", record=record, run_id=NEXT,
    )


def test_an_engine_created_done_row_survives_a_restage_without_order_rows(world) -> None:
    root, _, nxt = world
    out = _reasons(root, nxt, {"scope-1": {"id": "scope-1", "body": ENGINE_BODY}})
    assert out and out[0]["id"] == "scope-1" and "carried forward" in out[0]["reason"]


def test_a_widen_row_by_marker_body_carries_forward_too(world) -> None:
    root, prior, nxt = world
    _return(prior, "W1", "DONE: W1")
    out = _reasons(root, nxt, {"W1": {"id": "W1", "body": ENGINE_BODY}})
    assert out[0]["id"] == "W1"


def test_an_engine_row_that_did_not_finish_is_still_refused(world) -> None:
    root, prior, nxt = world
    _return(prior, "scope-1", "PARTIAL: scope-1\nnot done")
    with pytest.raises(ask_stage.AskStageError, match="ROWS-DROPPED-WITHOUT-REASON"):
        _reasons(root, nxt, {"scope-1": {"id": "scope-1", "body": ENGINE_BODY}})


def test_a_plan_row_that_is_not_engine_created_is_refused_unless_it_returned_done(world) -> None:
    root, prior, nxt = world
    raw = {"C1": {"id": "C1", "body": "a plan row\n"}}
    _return(prior, "C1", "PARTIAL: C1")
    with pytest.raises(ask_stage.AskStageError, match="ROWS-DROPPED-WITHOUT-REASON"):
        _reasons(root, nxt, raw)
    _return(prior, "C1", "DONE: C1")
    out = _reasons(root, nxt, raw)
    assert out[0]["id"] == "C1" and "engine-created" not in out[0]["reason"]


def test_a_refire_resumes_the_halted_run_id_unless_a_successor_is_minted() -> None:
    assert halt_refire.refire_target_run_id(PRIOR) == PRIOR
    assert halt_refire.refire_target_run_id(PRIOR, NEXT) == NEXT
    env = halt_refire.refire_next_action(call="c", run_id=PRIOR, sizing="s.yaml", halted="ledger-check", host="claude")
    assert env["resume"]["run_id"] == PRIOR


def test_a_minted_successor_holds_the_ledger_completed_rows_and_predecessor_link(world) -> None:
    root, prior, nxt = world
    (prior / "requirements.md").write_text("# ledger\nR5\n", encoding="utf-8")
    (prior / "own-edits.jsonl").write_text('{"path": "a.py"}\n', encoding="utf-8")
    (prior / "run.json").write_text(json.dumps({"register_baseline": {"R5": "abc"}, "all_of_pm_ask": True}), encoding="utf-8")
    (prior / "halted.json").write_text(json.dumps({"status": halted_run.STATUS_HALTED, "halted": "x"}), encoding="utf-8")
    out = halt_refire.inherit_predecessor_state(root, NEXT, PRIOR)
    assert out["ok"] is True and out["superseded"] is True
    assert (nxt / "requirements.md").read_text(encoding="utf-8") == "# ledger\nR5\n"
    assert '"a.py"' in (nxt / "own-edits.jsonl").read_text(encoding="utf-8")
    assert "scope-1" in row_returns.read(nxt)
    run = json.loads((nxt / "run.json").read_text(encoding="utf-8"))
    assert run["predecessor"] == PRIOR and run["register_baseline"] == {"R5": "abc"} and run["resumed_from"] == PRIOR
    marker = json.loads((prior / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == halted_run.STATUS_SUPERSEDED


def test_inheritance_never_overwrites_the_successor_and_refuses_self(world) -> None:
    root, prior, nxt = world
    (prior / "requirements.md").write_text("old\n", encoding="utf-8")
    (nxt / "requirements.md").write_text("mine\n", encoding="utf-8")
    halt_refire.inherit_predecessor_state(root, NEXT, PRIOR)
    assert (nxt / "requirements.md").read_text(encoding="utf-8") == "mine\n"
    assert halt_refire.inherit_predecessor_state(root, NEXT, NEXT)["ok"] is False


def test_the_production_stage_entry_inherits_the_predecessor_when_it_resumes_another_run(tmp_path, monkeypatch) -> None:
    plan_rel = "docs/plans/2026-10-14-carry.md"
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / plan_rel).write_text(
        "---\ntitle: f\n---\n# F\n\n## Tasks\n\n```yaml plan-tasks\n- id: T1\n  title: t\n  change_kind: code-edit\n"
        "  surface: pkg/a.py\n  writes:\n    - pkg/a.py\n```\n", encoding="utf-8", newline="\n",
    )
    monkeypatch.setattr(ask_stage, "engine_owner_rows", lambda *_: [])
    prior = _record(tmp_path, PRIOR)
    _return(prior, "scope-1", "DONE: scope-1\nmoved engine_symbols.py")
    (prior / "requirements.md").write_text("# ledger\nR13\n", encoding="utf-8")
    (prior / "halted.json").write_text(json.dumps({"status": halted_run.STATUS_HALTED, "halted": "x"}), encoding="utf-8")
    nxt = _record(tmp_path, NEXT, resumed_from=PRIOR)

    ask_stage.stage(tmp_path, run_id=NEXT, plan_rel=plan_rel)

    assert (nxt / "requirements.md").read_text(encoding="utf-8") == "# ledger\nR13\n"
    assert "scope-1" in row_returns.read(nxt)
    assert json.loads((nxt / "run.json").read_text(encoding="utf-8"))["predecessor"] == PRIOR
    assert json.loads((prior / "halted.json").read_text(encoding="utf-8"))["status"] == halted_run.STATUS_SUPERSEDED


def _halt_with_done_engine_row_and_order(repo) -> Path:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit import run_order
    from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import OLDER, REL

    rl.start(repo, OLDER)
    rl.bind(repo, OLDER, REL, ask_text="the ask")
    halted_run.write_halt_marker(record_dir(repo, OLDER), halted="criterion", sizing_rel=REL)
    home = record_dir(repo, OLDER)
    _return(home, "scope-1", "DONE: scope-1\nmoved engine_symbols.py")
    run_order.record(home, ["scope-1"], "2026-12-08T23:00:00Z")
    return home


def test_a_sizing_refire_after_order_rows_resumes_the_halted_run_id_through_dispatch_emit(repo) -> None:
    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import OLDER, REL

    _halt_with_done_engine_row_and_order(repo)
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    assert reply["run_id"] == OLDER


def test_a_halt_stamped_by_another_engine_is_the_deliberate_mint_and_names_its_successor(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record, op
    from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import OLDER, REL

    home = _halt_with_done_engine_row_and_order(repo)
    marker = json.loads((home / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker[halted_run.HALT_ENGINE_FIELD] = "a" * 40
    (home / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: "b" * 40)
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    assert reply["run_id"] != OLDER
    closed = json.loads((home / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert closed["status"] == halted_run.STATUS_SUPERSEDED and closed[halted_run.SUPERSEDED_EVIDENCE_FIELD]["successor"] == reply["run_id"]


def test_the_op_branch_decides_the_bound_run_through_refire_target_run_id(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import OLDER, REL

    _halt_with_done_engine_row_and_order(repo)
    calls: list = []
    real = halt_refire.refire_target_run_id
    monkeypatch.setattr(halt_refire, "refire_target_run_id", lambda *a: calls.append(a) or real(*a))
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    assert reply["run_id"] == OLDER and calls == [(OLDER, None)]


def test_the_op_branch_passes_the_minted_successor_only_for_a_deliberate_mint(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record, op
    from coordinator_core.ops.dispatch_emit.tests.test_refire_resumes_halted_run import OLDER, REL

    home = _halt_with_done_engine_row_and_order(repo)
    marker = json.loads((home / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker[halted_run.HALT_ENGINE_FIELD] = "a" * 40
    (home / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: "b" * 40)
    calls: list = []
    real = halt_refire.refire_target_run_id
    monkeypatch.setattr(halt_refire, "refire_target_run_id", lambda *a: calls.append(a) or real(*a))
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    assert reply["run_id"] != OLDER and calls == [(OLDER, reply["run_id"])]
