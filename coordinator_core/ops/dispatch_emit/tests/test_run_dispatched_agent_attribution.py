"""A run's reviewer edit is attributed to the run that holds the hunk; a foreign session's is not."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    co_tenant_owner,
    halted_record_ledger,
    own_edit_journal,
    run_token,
    run_write_prints,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.write_guards import _repo_root, record_run_own_edit

A, B = "runA", "runB"


def _live(monkeypatch: pytest.MonkeyPatch, *records: tuple) -> None:
    recs = [{"run_id": run_id, "session_id": session} for run_id, session in records]
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(recs))


def _manifest(root: Path, run_id: str, *writes: str) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"rows": [{"writes": list(writes)}]}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(tmp_path))
    _live(monkeypatch, (A, "S1"), (B, "S1"))
    _manifest(tmp_path, A, "other_a.py")
    _manifest(tmp_path, B, "other_b.py")
    (tmp_path / "shared.py").write_text("x = 1\n# note\n", encoding="utf-8")
    for agent in ("reviewer", "executor"):
        for run in (A, B):
            run_write_prints.bind_leg(tmp_path, run, agent)
    return tmp_path


def _hook(repo: Path, agent: str, old: str, new: str, session: str = "S1") -> None:
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "shared.py"), "old_string": old, "new_string": new},
        "session_id": session,
        "agent_id": agent,
        "cwd": str(repo),
    }
    assert record_run_own_edit.check(payload) is None


def _seed_executor_edit(repo: Path) -> None:
    own_edit_journal.append(record_dir(repo, A), "shared.py", "edit", "x = 0", "x = 1", run_id=A, agent_id="executor")


def test_reviewer_edit_outside_footprint_resolves_to_the_run_holding_the_hunk(repo: Path) -> None:
    _seed_executor_edit(repo)

    assert run_write_prints.resolve_run(repo, "S1", "reviewer", "shared.py") == A
    assert "reviewer" in run_write_prints._bound_agents(repo, A)


def test_reviewer_then_executor_edit_on_one_hunk_both_journal_and_replay(repo: Path) -> None:
    _seed_executor_edit(repo)

    _hook(repo, "reviewer", "# note", "# reviewed note")
    _hook(repo, "executor", "# reviewed note", "# final note")

    entries = own_edit_journal.entries(record_dir(repo, A))["shared.py"]
    assert [(e["agent_id"], e["run_id"]) for e in entries] == [("executor", A), ("reviewer", A), ("executor", A)]
    assert not own_edit_journal.journal_path(record_dir(repo, B)).exists()
    assert own_edit_journal.replay(b"x = 0\n# note\n", entries) == b"x = 1\n# final note\n"


def test_foreign_session_edit_on_that_hunk_is_not_attributed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_executor_edit(repo)
    _live(monkeypatch, (A, "S1"), (B, "S1"), ("runC", "S2"))
    run_write_prints.bind_leg(repo, "runC", "stranger")

    assert run_write_prints.resolve_run(repo, "S2", "stranger", "shared.py") == "runC"
    _hook(repo, "stranger", "# note", "# foreign", session="S3")

    assert len(own_edit_journal.entries(record_dir(repo, A))["shared.py"]) == 1
    assert own_edit_journal.entries(record_dir(repo, B)) == {}


def test_hunk_held_by_two_runs_stays_unresolved(repo: Path) -> None:
    _seed_executor_edit(repo)
    own_edit_journal.append(record_dir(repo, B), "shared.py", "edit", "a", "b", run_id=B, agent_id="other")

    assert run_write_prints.resolve_run(repo, "S1", "reviewer", "shared.py") is None


def test_write_print_holder_attributes_a_reviewer_write(repo: Path) -> None:
    run_write_prints.record(repo, A, ["shared.py"])

    assert run_write_prints.record_write(repo, "S1", "reviewer", str(repo / "shared.py")) == A
    assert "shared.py" in (run_write_prints.read(repo, A) or {})


def test_journal_lines_without_attribution_fields_still_read(tmp_path: Path) -> None:
    own_edit_journal.append(tmp_path, "p.py", "edit", "a", "b")
    own_edit_journal.append(tmp_path, "p.py", "edit", "b", "c", run_id=A, agent_id="rev")

    first, second = own_edit_journal.entries(tmp_path)["p.py"]
    assert "run_id" not in first and "agent_id" not in first
    assert (second["run_id"], second["agent_id"]) == (A, "rev")


def test_sibling_dirty_plan_is_not_recorded_as_the_runs_kept_hunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = "docs/plans/sibling-plan.md"
    mine = "own.py"
    own_edit_journal.append(record_dir(tmp_path, A), mine, "write", "", "x\n", run_id=A, agent_id="executor")
    monkeypatch.setattr(
        co_tenant_owner,
        "owner_of",
        lambda root, path, **kw: {"run_id": "runLive"} if path == plan else {"run_id": None},
    )

    assert halted_record_ledger._sibling_held(tmp_path, A, [plan, mine]) == {plan}


def test_path_the_run_wrote_is_kept_even_when_a_live_run_declares_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_edit_journal.append(record_dir(tmp_path, A), "both.py", "write", "", "x\n", run_id=A, agent_id="executor")
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda root, path, **kw: {"run_id": "runLive"})

    assert halted_record_ledger._sibling_held(tmp_path, A, ["both.py"]) == set()
