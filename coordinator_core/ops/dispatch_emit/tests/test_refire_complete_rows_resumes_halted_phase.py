"""A refire of a halted run whose rows are done resumes at the halted phase and never re-plans (834613 shape);
done-but-unlanded rows with only EM-owed rows left route past execute, never `nothing-executable` (02891a shape)."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halt_refire, halted_run, kept_work
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL

pytestmark = pytest.mark.complete

RUN = "ask-20261001T000000-aaaaaa"
NEW_RUN = "ask-20261002T000000-bbbbbb"
_EM_ROW = "  change_kind: verification\n  surface: some/C3.py\n  writes: []\n  em_run: true\n"
_PLAN_PHASES = ["plan", "plan_review", "plan_gate_rulings"]


@pytest.fixture(autouse=True)
def _no_bind(monkeypatch):
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)


def _plan(repo, rows) -> None:
    """`rows` is `[(id, disposition, spec yaml or ""), ...]`; an empty spec is a code-edit row writing some/<id>.py."""
    body = "".join(
        f"- id: {i}\n  title: T{i}\n  disposition: {d}\n"
        + (spec or f"  change_kind: code-edit\n  surface: some/{i}.py\n  writes:\n    - some/{i}.py\n")
        for i, d, spec in rows
    )
    path = repo / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n")


def _halt(repo, kind: str, rows, kept_ids) -> None:
    """A halted run of `kind` with no plan-gate record that kept finished chunks for `kept_ids`."""
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows)
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted=kind, sizing_rel=REL, plan_rel=PLAN_REL)
    paths = {}
    for i in kept_ids:
        target = repo / "some" / f"{i}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"print('x')\n")
        paths[f"some/{i}.py"] = i
    kept_work.write(record, kept_work.kept_chunks(repo, paths, {p: "halt-record-only" for p in paths}), None)


def _reply(repo) -> dict:
    return ask_gate._handler({"sizing_path": REL, "run_id": NEW_RUN}, repo_root=repo / ".git")


@pytest.mark.parametrize("kind", ["review_blocked", "commit", "refusal"])
def test_a_refire_with_every_row_done_carries_the_plan_and_resumes_at_the_halted_phase(repo, kind):  # noqa: F811
    _halt(repo, kind, [("C0", "open", ""), ("C1", "open", "")], ["C0", "C1"])
    phases = _reply(repo)["resume_phases"]
    assert [p for p in _PLAN_PHASES if p not in phases["reuse"]] == []
    assert "execute" in phases["reuse"]
    assert not set(_PLAN_PHASES) & set(phases["rerun"])
    assert {"review", "commit"} <= set(phases["rerun"])


def test_a_refire_with_an_undone_row_still_replans(repo):  # noqa: F811
    _halt(repo, "review_blocked", [("C0", "open", ""), ("C1", "open", "")], ["C0"])
    phases = _reply(repo)["resume_phases"]
    assert set(_PLAN_PHASES) <= set(phases["rerun"])
    assert not set(_PLAN_PHASES) & set(phases["reuse"])


def test_a_refire_with_a_pending_ruling_still_replans(repo, monkeypatch):  # noqa: F811
    _halt(repo, "review_blocked", [("C0", "open", ""), ("C1", "open", "")], ["C0", "C1"])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.requirements_ledger.pending_ruling_ids", lambda rows: ["J1"]
    )
    phases = _reply(repo)["resume_phases"]
    assert not set(_PLAN_PHASES) & set(phases["reuse"])


@pytest.mark.parametrize(
    "kind, phase", [("review_blocked", "review"), ("commit", "commit"), ("commit_stage", "commit")]
)
def test_the_refire_envelope_names_the_halted_phase_it_resumes_at(kind, phase):
    action = halt_refire.refire_next_action(call="x", run_id=RUN, sizing=REL, halted=kind, host="claude")
    assert action["resume"][halt_refire.RESUME_PHASE_KEY] == phase


def test_done_unlanded_rows_with_only_an_em_owed_row_left_route_past_execute(repo):  # noqa: F811
    _halt(repo, "commit", [("C0", "coded", ""), ("C1", "coded", ""), ("C3", "open", _EM_ROW)], ["C0", "C1"])
    reply = _reply(repo)
    assert reply.get("halt") is None, reply.get("halt")
    assert reply["resume_rows"] == ["C3"]
    phases = reply["resume_phases"]
    assert "execute" in phases["reuse"] and "commit" in phases["rerun"]
    assert not set(_PLAN_PHASES) & set(phases["rerun"])


def test_an_em_owed_only_plan_with_no_done_rows_still_halts_nothing_executable(repo):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, [("C0", "coded", ""), ("C3", "open", _EM_ROW)])
    reply = _reply(repo)
    assert reply["halt"]["kind"] == "nothing-executable"
    assert [r["id"] for r in reply["halt"]["rows"]] == ["C3"]


def test_a_gated_only_remainder_still_halts_even_with_done_rows(repo):  # noqa: F811
    gated = (
        "  change_kind: code-edit\n  surface: some/G1.py\n  writes:\n    - some/G1.py\n"
        "  external_gate:\n    - owner_repo: other-repo\n      requires: landed-work\n"
    )
    _halt(repo, "commit", [("C0", "coded", ""), ("G1", "open", gated)], ["C0"])
    assert _reply(repo)["halt"]["kind"] == "nothing-executable"
