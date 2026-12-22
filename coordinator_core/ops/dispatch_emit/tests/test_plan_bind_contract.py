"""Tests of the distinct-plan bind contract."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import plan_bind_contract as pbc

RUN = "warp-fixture-20260101T000000-aaaaaa"
SIZING = "state/sizings/2026-01/2026-01-01-fixture-aaaaaa.yaml"

SPINE = """## Tasks

```yaml plan-tasks
- id: C1
  title: old one
  disposition: voided
- id: C2
  title: old two
  disposition: voided
- id: C4
  title: build
  disposition: open
  writes: [a.py, b.py, c.py]
  acceptance: "pytest tests/test_a.py::test_one passes."
- id: C3
  title: prove
  disposition: open
  writes: [d.py]
  depends_on:
  - chunk: C4
    gate_kind: output-consumption-runtime
  body: |
    evidence_ids:
    - E-1
    - E-2
```
"""


def _plan(status: str = "draft", sizing: str = SIZING, spine: str = SPINE) -> str:
    return f"---\ntitle: t\ncreated: 2026-01-02\nstatus: {status}\nsizing_object: {sizing}\n---\n\n{spine}"


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _run(root: Path, run_id: str = RUN, **run_fields) -> Path:
    record = root / "state" / "warp" / run_id
    _write_json(record / "run.json", {"sizing_rel": SIZING, **run_fields})
    return record


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text("plan: docs/plans/2026-01/plan.md\n", encoding="utf-8")
    record = _run(root)
    _write_json(record / "halted.json", {"status": "halted", "halted": "parked", "sizing_rel": SIZING})
    return root


def _draft(root: Path, text: str = "") -> pbc.Draft:
    source = root.parent / "outside" / "plan.md"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes((text or _plan()).encode("utf-8"))
    return pbc.read_draft(root, str(source), hashlib.sha256(source.read_bytes()).hexdigest())


def _record(state: str = "bound", sha: str = "a" * 64) -> dict:
    return {
        "state": state, "bind_id": "b1", "plan_path": "docs/plans/2026-01/plan-x.md", "plan_sha256": sha,
        "source_path": "/elsewhere/plan.md", "scope_approval_id": None, "previous_plan_edge": None,
        "chain": [RUN], "carried": [],
    }


def _names(blockers: list) -> set:
    return {b["name"] for b in blockers}


def test_complete_record_resolves_the_bound_plan(repo):
    _write_json(repo / "state/warp" / RUN / pbc.BIND_FILE, _record())
    bound = pbc.bound_plan(repo, RUN)
    assert bound is not None and bound.plan_path == "docs/plans/2026-01/plan-x.md"


@pytest.mark.parametrize("data", [None, _record("pending"), {"state": "bound"}, _record(sha="abc"), [1]])
def test_absent_pending_or_malformed_record_does_not_resolve(repo, data):
    if data is not None:
        _write_json(repo / "state/warp" / RUN / pbc.BIND_FILE, data)
    assert pbc.bound_plan(repo, RUN) is None


def test_strict_reader_raises_on_a_malformed_record(repo):
    _write_json(repo / "state/warp" / RUN / pbc.BIND_FILE, {"state": "bound"})
    with pytest.raises(pbc.BindRecordMalformed):
        pbc.bound_plan(repo, RUN, strict=True)


def test_read_draft_refuses_other_bytes_and_in_repo_paths(repo):
    draft = _draft(repo)
    draft.path.write_bytes(draft.data + b" ")
    with pytest.raises(pbc.PlanBindRefused) as changed:
        pbc.read_draft(repo, str(draft.path), draft.sha256)
    assert draft.sha256 in str(changed.value)
    assert hashlib.sha256(draft.data + b" ").hexdigest() in str(changed.value)
    inside = repo / "plan.md"
    inside.write_bytes(draft.data)
    for bad in (str(inside), "plan.md", str(repo.parent / "outside")):
        with pytest.raises(pbc.PlanBindRefused):
            pbc.read_draft(repo, bad, draft.sha256)


def test_inspect_reports_rows_writes_and_evidence(repo):
    seen = pbc.inspect(_plan(), repo / "docs/plans/2026-01/plan-x.md")
    assert seen["dispatchable_rows"] == ["C4"]
    assert seen["writes"]["union"] == ["a.py", "b.py", "c.py"]
    assert [r["id"] for r in seen["retired_rows"]] == ["C1", "C2"]
    assert [(r["id"], r["waits_on"]) for r in seen["waiting_rows"]] == [("C3", ["C4"])]
    assert seen["owed_evidence"]["C3"]["ids"] == ["E-1", "E-2"]
    assert seen["owed_evidence"]["C4"]["ids"] == ["tests/test_a.py::test_one"]
    assert not (repo / "docs").exists()


def test_unreadable_evidence_is_null_with_a_reason(repo):
    spine = "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  body: owes evidence ids E1 to E3\n```\n"
    owed = pbc.inspect(_plan(spine=spine), repo / "docs/p.md")["owed_evidence"]["C1"]
    assert owed["ids"] is None and owed["reason"]


def test_all_seventeen_owed_evidence_ids_are_reported_in_order(repo):
    ids = [f"E-{n}" for n in range(1, 18)]
    listed = "".join(f"    - {i}\n" for i in ids)
    spine = SPINE.replace("    - E-1\n    - E-2\n", listed)
    seen = pbc.inspect(_plan(spine=spine), repo / "docs/plans/2026-01/plan-x.md")
    assert seen["owed_evidence"]["C3"]["ids"] == ids


def test_draft_with_the_old_plans_name_gets_its_own_destination(repo):
    draft = _draft(repo)
    assert pbc.destination(repo, RUN, draft) == f"docs/plans/2026-01/plan-{draft.sha256[:12]}.md"


def test_chain_reaches_ancestors_and_successors(repo):
    _run(repo, "run-old")
    _run(repo, resumed_from="run-old", successor_runs=["run-new"])
    _run(repo, "run-new")
    assert set(pbc.chain_of(repo, RUN)) == {RUN, "run-old", "run-new"}


def test_chain_over_the_cap_is_refused(repo):
    ids = [RUN, *(f"run-{n}" for n in range(pbc.CARRIED_HOP_CAP))]
    for here, after in zip(ids, [*ids[1:], None]):
        _run(repo, here, successor_runs=[after] if after else [])
    with pytest.raises(pbc.PlanBindRefused) as refused:
        pbc.chain_of(repo, RUN)
    assert refused.value.blocker == pbc.BLOCKER_CHAIN_CAP


@pytest.mark.parametrize("content", [None, "{not json"])
def test_chain_with_an_unreadable_member_is_refused(repo, content):
    _run(repo, successor_runs=["run-gone"])
    if content:
        path = repo / "state/warp/run-gone/run.json"
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
    with pytest.raises(pbc.PlanBindRefused) as refused:
        pbc.chain_of(repo, RUN)
    assert refused.value.blocker == pbc.BLOCKER_CHAIN_MEMBER


def _tree(root: Path) -> dict:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_clean_halted_run_has_no_blockers_and_nothing_is_written(repo):
    draft = _draft(repo)
    before = _tree(repo)
    assert pbc.bind_blockers(repo, RUN, draft, "approval-1") == []
    assert _tree(repo) == before


def test_approved_draft_needs_no_scope_approval(repo):
    assert pbc.bind_blockers(repo, RUN, _draft(repo, _plan(status="approved")), None) == []


def test_each_bind_blocker_is_reported_by_name(repo, monkeypatch):
    record = repo / "state/warp" / RUN
    draft = _draft(repo, _plan(sizing="state/sizings/2026-01/other.yaml"))
    _write_json(record / "halted.json", {"status": "resumed", "sizing_rel": SIZING})
    (record / "held.json").write_text("{bad", encoding="utf-8")
    _write_json(record / pbc.BIND_FILE, _record())
    target = repo / pbc.destination(repo, RUN, draft)
    target.parent.mkdir(parents=True)
    target.write_text("other", encoding="utf-8")
    _run(repo, successor_runs=["run-gone"])
    monkeypatch.setattr(pbc.halted_run, "fire_live", lambda root, run_id: True)
    assert _names(pbc.bind_blockers(repo, RUN, draft, None)) == {
        pbc.BLOCKER_NOT_HALTED, pbc.BLOCKER_LIVE, pbc.BLOCKER_HELD, pbc.BLOCKER_SIZING,
        pbc.BLOCKER_DESTINATION, pbc.BLOCKER_APPROVAL, pbc.BLOCKER_CHAIN_MEMBER, pbc.BLOCKER_BOUND_ELSEWHERE,
    }


def test_malformed_bind_record_blocks(repo):
    _write_json(repo / "state/warp" / RUN / pbc.BIND_FILE, {"state": "bound"})
    assert _names(pbc.bind_blockers(repo, RUN, _draft(repo), "a1")) == {pbc.BLOCKER_BIND_RECORD}
