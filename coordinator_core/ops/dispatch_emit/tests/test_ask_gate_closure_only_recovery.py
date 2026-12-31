"""ask_gate reads the bound run's closure evidence before it resumes rows or refuses on them."""

from __future__ import annotations

import subprocess
import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halt_refire, sizing_fire
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, ResumePlan
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

pytestmark = pytest.mark.complete

RUN = "warp-2026-12-03-closure-20261203T120000-a1b2c3"
SHA = "0123456789abcdef0123456789abcdef01234567"


def _evidence(repo, *, notes=()):  # noqa: F811
    """A bound-run record whose plan has A1 coded at SHA and A2, A3 open."""
    _plan(repo, rows=[("A1", "open"), ("A2", "open"), ("A3", "open")])
    path = repo / PLAN_REL
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "- id: A1\n  title: TA1\n  disposition: open\n",
            f"- id: A1\n  title: TA1\n  disposition: coded\n  disposition_ref: {SHA}\n",
        ),
        encoding="utf-8", newline="\n",
    )
    record = repo / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True, exist_ok=True)
    (record / "resume.json").write_text(json.dumps({"resume_plan_rel": PLAN_REL}), encoding="utf-8")
    if notes:
        (record / "notes.jsonl").write_text(
            "".join(json.dumps({"note": n, "at": "t"}) + "\n" for n in notes), encoding="utf-8",
        )


def _resumes(monkeypatch, incomplete):
    def fixed(*a, **k):
        return ResumePlan(plan_rel=PLAN_REL, incomplete=tuple(incomplete))

    monkeypatch.setattr(sizing_fire, "resumable_plan", fixed)
    monkeypatch.setattr(ask_gate, "resumable_plan", fixed)


def test_landed_rows_leave_the_resume_and_only_the_owed_rows_run(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo)
    _resumes(monkeypatch, ["A1", "A2", "A3"])
    v = ask_gate.gate(repo, REL, run_id=RUN)
    assert v.halt is None and v.arm == "s", v
    assert v.resume_rows == ["A2", "A3"]


def test_without_evidence_the_resume_keeps_every_incomplete_row(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo)
    _resumes(monkeypatch, ["A1", "A2", "A3"])
    assert ask_gate.gate(repo, REL).resume_rows == ["A1", "A2", "A3"]
    assert ask_gate.gate(repo, REL, run_id="warp-2026-12-03-none-20261203T120000-ffffff").resume_rows == [
        "A1", "A2", "A3",
    ]


def test_an_em_note_naming_rows_never_narrows_the_owed_set(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo, notes=["run only A3: the falsifier was revised"])
    _resumes(monkeypatch, ["A1", "A2", "A3"])
    assert ask_gate.gate(repo, REL, run_id=RUN).resume_rows == ["A2", "A3"]


def test_every_incomplete_row_landed_replies_the_landed_exit(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo)
    _resumes(monkeypatch, ["A1"])
    v = ask_gate.gate(repo, REL, run_id=RUN)
    assert v.arm is None and v.halt["kind"] == "refusal" and v.halt["landed_sha"] == SHA, v.halt
    action = v.halt["next_action"]
    assert halt_refire.is_exit_next_action(action) and action["route"] == halt_refire.ROUTE_LANDED
    assert v.resume_rows is None


def test_a_delivered_memo_row_is_in_neither_the_resume_nor_the_landed_exit(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo)
    monkeypatch.setattr(ask_gate, "_memo_lifecycle_ids", lambda *a, **k: frozenset({"A3"}))
    _resumes(monkeypatch, ["A1", "A2", "A3"])
    assert ask_gate.gate(repo, REL, run_id=RUN).resume_rows == ["A2"]
    _resumes(monkeypatch, ["A1", "A3"])
    v = ask_gate.gate(repo, REL, run_id=RUN)
    assert v.halt["next_action"]["route"] == halt_refire.ROUTE_LANDED


def test_an_open_row_with_no_landing_evidence_still_resumes(repo, monkeypatch):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _evidence(repo)
    _resumes(monkeypatch, ["A2"])
    v = ask_gate.gate(repo, REL, run_id=RUN)
    assert v.halt is None and v.resume_rows == ["A2"]


def _chain_repo(tmp_path, marker_sha):
    import subprocess

    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    root = tmp_path / "chain"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t.example"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (root / "a.txt").write_text("a", encoding="utf-8")
    git_setup.run(["git", "add", "."], cwd=root, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    pred, succ = "ask-20261023T145034-5e68da", "ask-20261023T145034-3c1297"
    parent = {"schema": "ask-parent", "version": 1, "parent_id": "p", "confirm_split": False, "runs": [
        {"run_id": pred, "label": "first", "after": [], "slice_sizing": "state/sizings/a.yaml", "status": "ready"},
        {"run_id": succ, "label": "second", "after": [pred], "slice_sizing": "state/sizings/b.yaml", "status": "after"},
    ]}
    for rid in (pred, succ):
        (root / RECORD_DIR_ROOT / rid).mkdir(parents=True)
    (root / RECORD_DIR_ROOT / succ / "parent.json").write_text(json.dumps(parent), encoding="utf-8")
    (root / RECORD_DIR_ROOT / pred / "halted.json").write_text(
        json.dumps({"status": "landed", "halted": "commit", "sizing_rel": "state/sizings/a.yaml",
                    "sha": head if marker_sha == "HEAD" else marker_sha}), encoding="utf-8",
    )
    git_setup.run(["git", "add", RECORD_DIR_ROOT], cwd=root, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "commit", "-q", "-m", "records"], cwd=root, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return root, pred, succ, contract


@pytest.mark.spawns_process
def test_a_landed_predecessor_with_no_status_is_credited_without_a_refire(tmp_path):
    root, pred, succ, contract = _chain_repo(tmp_path, "HEAD")
    assert ask_gate._credit_evidenced_predecessors(root, succ) == [pred]
    status = json.loads((root / contract.status_rel(pred)).read_text(encoding="utf-8"))
    assert status["status"] == "landed" and status["sha"]
    assert ask_gate._credit_evidenced_predecessors(root, succ) == []


@pytest.mark.spawns_process
def test_a_predecessor_landed_at_a_non_ancestor_sha_is_not_credited(tmp_path):
    root, pred, succ, contract = _chain_repo(tmp_path, "f" * 40)
    assert ask_gate._credit_evidenced_predecessors(root, succ) == []
    assert not (root / contract.status_rel(pred)).exists()
