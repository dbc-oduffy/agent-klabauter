"""Tests of dispatch.bind_distinct_plan."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import distinct_plan_bind_op as op
from coordinator_core.ops.dispatch_emit import plan_bind_contract as pbc
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

OLD_RUN = "warp-fixture-20260101T000000-aaaaaa"
RUN = "warp-fixture-20260102T000000-bbbbbb"
NEXT_RUN = "warp-fixture-20260103T000000-cccccc"
CHAIN = (OLD_RUN, RUN, NEXT_RUN)
OLD_PLAN = "docs/plans/2026-01/plan.md"
SIZINGS = {r: f"state/sizings/2026-01/2026-01-0{i + 1}-fixture.yaml" for i, r in enumerate(CHAIN)}
SPINE = """## Tasks

```yaml plan-tasks
- id: C4
  title: build
  disposition: open
  writes: [a.py]
```
"""


def _json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _sizing(root: Path, rel: str, words: str) -> None:
    doc = {
        "schema": "sizing-object", "intent": "carry the register", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "plan": OLD_PLAN, "pm_verbatims": [{"turn": 1, "text": words}],
    }
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for i, run_id in enumerate(CHAIN):
        _sizing(root, SIZINGS[run_id], f"the PM words held by member number {i}")
        rl.start(root, run_id)
        rl.bind(root, run_id, SIZINGS[run_id], ask_text=f"the ask text of member number {i}")
        notes = record_dir(root, run_id) / rl.NOTES_FILE
        notes.write_text(json.dumps({"note": f"note of member {i}", "at": f"2026-01-0{i + 1}T00:00:00Z"}) + "\n",
                         encoding="utf-8")
    links = {OLD_RUN: {rl.SUCCESSORS_FIELD: [RUN]}, RUN: {"resumed_from": OLD_RUN, rl.SUCCESSORS_FIELD: [NEXT_RUN]}}
    for run_id, extra in links.items():
        rl._write_run(record_dir(root, run_id), {**rl.read_run(record_dir(root, run_id)), **extra})
    next_dir = record_dir(root, NEXT_RUN)
    rl._write_run(next_dir, {**rl.read_run(next_dir), "all_of_pm_ask": True,
                             rl.ALL_OF_AT_FIELD: "2026-02-01T00:00:00.000000Z"})
    for run_id in CHAIN:
        base = record_dir(root, run_id)
        _json(base / "halted.json", {"status": "halted", "halted": "parked", "sizing_rel": SIZINGS[run_id]})
        _json(base / "resume.json", {"resume_plan_rel": OLD_PLAN})
        _json(base / "manifest.json", {"plan": OLD_PLAN})
    return root


@pytest.fixture()
def params(repo: Path) -> dict:
    source = repo.parent / "outside" / "plan.md"
    source.parent.mkdir()
    source.write_bytes(
        f"---\ntitle: t\ncreated: 2026-01-02\nstatus: draft\nsizing_object: {SIZINGS[RUN]}\n---\n\n{SPINE}".encode()
    )
    return {"run_id": RUN, "draft_path": str(source), "plan_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "scope_approval_id": "approval-1"}


def _foreign_records(root: Path) -> dict:
    """Every run-record file the bind must not change."""
    keep = {}
    for run_id in CHAIN:
        for path in record_dir(root, run_id).iterdir():
            if run_id != RUN or path.name in ("halted.json", "resume.json", "manifest.json"):
                keep[path] = path.read_bytes()
    return keep


def _tree(root: Path) -> dict:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and ".coordinator-local" not in p.parts}


def _edge(root: Path) -> str:
    return yaml.safe_load((root / SIZINGS[RUN]).read_text(encoding="utf-8"))["plan"]


def _assert_complete(root: Path, params: dict) -> None:
    bound = pbc.bound_plan(root, RUN)
    assert bound is not None and _edge(root) == bound.plan_path
    assert (root / bound.plan_path).read_bytes() == Path(params["draft_path"]).read_bytes()
    assert bound.previous_plan_edge == OLD_PLAN and set(bound.chain) == set(CHAIN)
    held = {e["note"] for e in rl.carried_notes(root, RUN)}
    assert held == {f"note of member {i}" for i in range(3)}
    register = rr.read_register((root / SIZINGS[RUN]).read_text(encoding="utf-8"))
    texts = {r[rr.ROW_TEXT] for r in register.rows}
    for i in range(3):
        assert {f"the PM words held by member number {i}", f"the ask text of member number {i}"} <= texts
    run = rl.read_run(record_dir(root, RUN))
    assert run["all_of_pm_ask"] is True
    assert rl.SUPERSEDES_FIELD not in run


def test_bind_carries_the_chain_and_leaves_other_records_alone(repo, params):
    before = _foreign_records(repo)
    out = op.bind(repo, params)
    assert out["ok"] and out["applied"], out
    assert {(c["kind"], c["origin"]) for c in out["carried"]} >= {("note", OLD_RUN), ("note", NEXT_RUN),
                                                                   ("register_row", NEXT_RUN)}
    assert _foreign_records(repo) == before
    _assert_complete(repo, params)


def test_repeat_call_applies_nothing(repo, params):
    first = op.bind(repo, params)
    tree = _tree(repo)
    again = op.bind(repo, params)
    assert again["ok"] and again["applied"] is False and again["bind_id"] == first["bind_id"], again
    assert _tree(repo) == tree


def test_changed_draft_and_blockers_write_nothing(repo, params):
    tree = _tree(repo)
    assert not op.bind(repo, {**params, "plan_sha256": "0" * 64})["ok"]
    refused = op.bind(repo, {k: v for k, v in params.items() if k != "scope_approval_id"})
    assert [b["name"] for b in refused["blockers"]] == [pbc.BLOCKER_APPROVAL], refused
    assert _tree(repo) == tree


def test_lock_timeout_is_a_refusal(repo, params, monkeypatch):
    monkeypatch.setattr(op, "LOCK_WAIT_SECS", 0.05)
    tree = _tree(repo)
    with op.held_lock(record_dir(repo, RUN) / pbc.BIND_FILE):
        out = op.bind(repo, params)
    assert not out["ok"] and "lock" in out["refusal"], out
    assert _tree(repo) == tree


def _fail_nth(monkeypatch, target, name: str, nth: int) -> None:
    real = getattr(target, name)
    calls = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        if len(calls) == nth:
            raise OSError("injected")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapper)


@pytest.mark.parametrize("target,name,nth", [
    (op, "_write", 1),  # plan copy
    (op, "_write", 2),  # pending record
    (rl, "carry_notes", 1),
    (rl, "_carry_register", 1),
    (rl, "_carry_register", 2),
    (rl, "_mutate_register", 1),
    (op, "_move_edge", 1),
    (op, "_write", 3),  # bound record
])
def test_a_failure_before_each_write_is_completed_by_a_repeat(repo, params, monkeypatch, target, name, nth):
    before = _foreign_records(repo)
    with monkeypatch.context() as patch:
        _fail_nth(patch, target, name, nth)
        assert not op.bind(repo, params)["ok"]
    assert pbc.bound_plan(repo, RUN) is None
    out = op.bind(repo, params)
    assert out["ok"] and out["applied"], out
    assert _foreign_records(repo) == before
    _assert_complete(repo, params)


def test_an_incomplete_carry_stays_pending(repo, params, monkeypatch):
    monkeypatch.setattr(rl, "_carry_register", lambda *a, **k: ([], None))
    out = op.bind(repo, params)
    assert not out["ok"] and "carry incomplete" in out["refusal"], out
    assert pbc.read_bind_record(repo, RUN)["state"] == pbc.STATE_PENDING
    assert _edge(repo) == OLD_PLAN


def test_a_note_a_successor_retracted_is_not_carried(repo, params):
    [note] = [e for e in rl._note_entries(record_dir(repo, OLD_RUN), OLD_RUN)]
    rl._retract_everywhere(repo, NEXT_RUN, note, "withdrawn", "em")
    out = op.bind(repo, params)
    assert out["ok"], out
    assert note["note"] not in {c["text"] for c in out["carried"]}
    assert note["note"] not in {e["note"] for e in rl.carried_notes(repo, RUN) if e["retracted"] is None}


def test_mixed_line_endings_are_refused_and_one_kind_is_not(repo, params):
    source = Path(params["draft_path"])
    lf = source.read_bytes()
    for data, names in ((lf.replace(b"\n", b"\r\n", 3), [pbc.BLOCKER_LINE_ENDINGS]), (lf.replace(b"\n", b"\r\n"), None)):
        source.write_bytes(data)
        out = op.bind(repo, {**params, "plan_sha256": hashlib.sha256(data).hexdigest()})
        assert (None if out["ok"] else [b["name"] for b in out["blockers"]]) == names, out
