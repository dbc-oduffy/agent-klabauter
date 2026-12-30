"""ask_gate splits a research sizing that names writes into a ready research run and an after-held build run."""

from __future__ import annotations

import json
import re
import shutil

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_gate import _handler, gate
from coordinator_core.ops.dispatch_emit.research_emit import write_ask
from coordinator_core.ops.requirement_register import read_register, register_pins
from coordinator_core.roadmap.prep_gate import gate_plan
from coordinator_core.warp_fire import fire_command

REL = "state/sizings/2026-10-29-split-gate.yaml"
RESEARCH = {"value_class": "scouts", "appetite": "small", "sources": ["web"], "questions": ["why?"]}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _put(repo, research, **fields):
    doc = {
        "schema": "sizing-object",
        "name": "split fixture",
        "intent": "research then write",
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "spec-dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123",
        "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": None},
        "research": research,
        **fields,
    }
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


@pytest.mark.parametrize(("writes", "value_class", "output"), [
    ([], "scouts", "synthesis.md"),
    (["docs/a.md"], "scouts", "synthesis.md"),
    ([], "spike", "verdict.md"),
])
def test_default_split_prepares_a_research_contract_and_keeps_the_product_contract(
    repo, writes, value_class, output,
):
    mixed = "Find the supported format, implement the exporter, and pass its integration test."
    questions = ["Which export format is supported?", "Which fields are required?"]
    (repo / "docs").mkdir(exist_ok=True)
    _put(
        repo, {**RESEARCH, "value_class": value_class, "questions": questions, "then_build": True},
        pm_verbatims=[{"turn": 0, "text": mixed}],
        exit_criterion={"statement": mixed, "accepted": None},
        acceptance_rows=[{
            "statement": "Implement the exporter", "writes": ["docs/a.md"],
            "check": "python -m pytest tests/test_export.py",
        }],
        requirement_register={
            "sources": [{"doc": REL, "ref": "pm_verbatims"}],
            "rows": [{"id": "R7", "source_text": mixed, "anchor": "pm_verbatims turn 0",
                      "surface": "cli", "status": "open", "claimed_by": []}],
        },
    )
    original = (repo / REL).read_bytes()
    parent = yaml.safe_load(original)

    verdict = _handler({"sizing_path": REL, **({"writes": writes} if writes else {})}, repo)
    assert verdict["halt"]["kind"] == "research", verdict
    research, build = (verdict["halt"]["split"][key] for key in ("research", "build"))
    assert build["after"] == [research["run_id"]]
    research_text = (repo / research["sizing"]).read_text(encoding="utf-8")
    research_doc = yaml.safe_load(research_text)
    build_doc = yaml.safe_load((repo / build["sizing"]).read_text(encoding="utf-8"))
    assert (repo / REL).read_bytes() == original
    for key in ("intent", "pm_verbatims", "requirement_register", "exit_criterion", "acceptance_rows"):
        assert build_doc[key] == parent[key]
    assert build_doc["route"] == "spec-dispatch" and build_doc.get("writes", []) == writes
    assert research_doc["pm_verbatims"] == parent["pm_verbatims"]
    assert "acceptance_rows" not in research_doc
    register = read_register(research_text)
    row, = register.rows
    criterion = research_doc["exit_criterion"]["statement"]
    assert row["id"] != "R7" and row["status"] == "open"
    assert row["source_text"] == criterion
    assert all(q in criterion for q in questions)
    assert output in criterion and "trail.yaml" in criterion
    assert mixed not in criterion
    ask = write_ask(repo, "scratch/evidence-brief", "unused", questions, intent=research_doc["intent"])
    producer_brief = (repo / ask).read_text(encoding="utf-8")
    assert all(f"`## {question}`" in producer_brief for question in questions)
    assert "`Evidence: outputs/<file>`" in producer_brief

    rel = research["sizing"]
    row_id = row["id"]
    plan_header = {
        "title": "Research evidence", "status": "draft", "created": "2026-10-29",
        "author": "fixture-session", "census": [], "capabilities": [],
        "sizing_object": rel,
        "prime_exit_criterion": {"statement": criterion, "derived_from": rel},
        "register_claims": {"sizing": rel, "rows": [row_id], "pins": register_pins(register, [row_id])},
    }
    plan_rows = [{
        "id": "C1", "title": "Archive research evidence", "body": criterion,
        "change_kind": "script-edit", "writes": ["docs/research/synthesis.md"],
        "disposition": "open", "register_rows": [row_id], "queue_scope": "project",
    }]
    path = repo / research_doc["plan"]
    path.parent.mkdir(parents=True)
    (repo / "docs" / "research").mkdir()
    plan = f"---\n{yaml.safe_dump(plan_header)}---\n\n## Tasks\n\n```yaml plan-tasks\n{yaml.safe_dump(plan_rows)}```\n"
    path.write_text(plan, encoding="utf-8")
    classes = gate_plan(repo, path)["classes"]
    for key in ("PRIME_EXIT", "REGISTER", "SPINE", "SCHEMA"):
        assert classes[key]["status"] == "PASS", classes[key]


def test_the_multi_path_line_the_criterion_states_passes_the_citation_check():
    from coordinator_core.ops.dispatch_emit.research_build_split import (
        _research_evidence_criterion,
        research_from_criterion,
    )
    from coordinator_core.ops.research_close import _verify_answer

    criterion = _research_evidence_criterion(RESEARCH)
    line = re.search(r"`(Evidence: outputs/<file>, [^`]*)`", criterion)[1]
    names = iter(["outputs/a.md", "outputs/b.md"])
    line = re.sub(r"outputs/<file>", lambda _: next(names), line)
    _verify_answer(f"## why?\n\nBecause.\n\n{line}\n", ("why?",), {"outputs/a.md", "outputs/b.md"})
    assert research_from_criterion(criterion)["questions"] == ["why?"]


def test_a_criterion_in_the_single_path_wording_still_reads_back():
    from coordinator_core.ops.dispatch_emit.research_build_split import research_from_criterion

    text = (
        "`coordinator-invoke research.close` records `trail.yaml` for the reserved research child with a "
        "`synthesis.md` containing an answer under each heading `## why?`. In each section add "
        "`Evidence: outputs/<file>` for a supporting file included in the close outputs. "
        "Check the recorded trail with `git show <close-sha>:<trail-path>`."
    )
    assert research_from_criterion(text) == {"value_class": None, "questions": ["why?"]}


@pytest.mark.parametrize("writes", [
    ["docs/research/2026-12-22-report.md"],
    ["docs\\research\\report.md", "./docs/research/a/b.md"],
])
def test_report_only_writes_get_the_plain_research_halt_and_mint_nothing(repo, writes):
    (repo / "docs" / "research" / "a").mkdir(parents=True)
    _put(repo, RESEARCH)
    before = sorted((repo / "state" / "sizings").iterdir())
    verdict = _handler({"sizing_path": REL, "writes": writes}, repo)
    assert verdict["halt"]["kind"] == "research" and "split" not in verdict["halt"], verdict
    assert len(verdict["halt"]["fire"]) == 1
    assert sorted((repo / "state" / "sizings").iterdir()) == before


@pytest.mark.parametrize("other", [
    "src/a.py",
    "docs/research/../x.md",
    "docs/research-tools/x.md",
    "docs/research/data.json",
])
def test_a_write_that_is_not_a_report_splits_and_the_build_keeps_every_write(repo, other):
    _put(repo, RESEARCH)
    writes = ["docs/research/report.md", other]
    split = gate(repo, REL, writes=writes).halt["split"]
    build_doc = yaml.safe_load((repo / split["build"]["sizing"]).read_text(encoding="utf-8"))
    assert build_doc["writes"] == writes


def test_gate_default_entry_yields_ready_research_and_held_build(repo):
    _put(repo, RESEARCH)
    v = gate(repo, REL, writes=["docs/a.md", "docs/b.md"])
    assert v.arm is None and v.halt["kind"] == "research"
    split = v.halt["split"]
    r, b = split["research"], split["build"]
    assert (r["status"], b["status"]) == ("ready", "after")
    assert b["after"] == [r["run_id"]]
    assert v.halt["fire"] == [fire_command(r["sizing"])]
    research_doc = yaml.safe_load((repo / r["sizing"]).read_text(encoding="utf-8"))
    build_doc = yaml.safe_load((repo / b["sizing"]).read_text(encoding="utf-8"))
    assert "research" in research_doc and "writes" not in research_doc
    assert "research" not in build_doc and build_doc["writes"] == ["docs/a.md", "docs/b.md"]
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    parent = json.loads((repo / contract.parent_record_rel(split["parent_id"])).read_text(encoding="utf-8"))
    by_id = {x["run_id"]: x for x in parent["runs"]}
    assert by_id[b["run_id"]]["after"] == [r["run_id"]]
    assert by_id[b["run_id"]]["status"] == "after" and by_id[r["run_id"]]["status"] == "ready"


def test_then_build_with_empty_writes_splits_a_writes_less_build_sibling(repo):
    _put(repo, {**RESEARCH, "then_build": True})
    v = gate(repo, REL, writes=[])
    assert v.arm is None and v.halt["kind"] == "research"
    split = v.halt["split"]
    r, b = split["research"], split["build"]
    assert (r["status"], b["status"]) == ("ready", "after")
    assert b["after"] == [r["run_id"]]
    build_doc = yaml.safe_load((repo / b["sizing"]).read_text(encoding="utf-8"))
    assert "research" not in build_doc and "writes" not in build_doc and build_doc["route"] == "spec-dispatch"
    research_doc = yaml.safe_load((repo / r["sizing"]).read_text(encoding="utf-8"))
    assert "then_build" not in research_doc["research"]


def test_no_then_build_and_empty_writes_stays_a_bare_research_halt(repo):
    _put(repo, RESEARCH)
    v = gate(repo, REL, writes=[])
    assert v.halt["kind"] == "research" and "split" not in v.halt
    _put(repo, {**RESEARCH, "then_build": False})
    assert "split" not in gate(repo, REL, writes=[]).halt


def test_notebooklm_without_targets_or_questions_defaults_to_notebook_a(repo):
    _put(repo, {"value_class": "scouts", "appetite": "small", "sources": ["notebooklm"]})
    v = gate(repo, REL, writes=["docs/a.md"])
    assert v.arm is None and v.halt["kind"] == "research"
    r = v.halt["split"]["research"]
    doc = yaml.safe_load((repo / r["sizing"]).read_text(encoding="utf-8"))
    assert doc["research"]["targets"] == [{"source": "notebooklm", "ref": "A"}]


def test_notebooklm_targets_derive_from_questions(repo):
    _put(repo, {**RESEARCH, "sources": ["notebooklm"], "questions": ["topic a", "topic b"]})
    v = gate(repo, REL, writes=["docs/a.md"])
    r = v.halt["split"]["research"]
    doc = yaml.safe_load((repo / r["sizing"]).read_text(encoding="utf-8"))
    assert [t["ref"] for t in doc["research"]["targets"]] == ["topic a", "topic b"]


def test_fanout_refusal_leaves_no_derived_sizings(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_fanout

    monkeypatch.setattr(ask_fanout, "fanout", lambda params, root: {"exit_code": 2, "error": "refused"})
    _put(repo, RESEARCH)
    v = gate(repo, REL, writes=["docs/a.md"])
    assert v.arm is None and "split" not in v.halt
    assert [p.name for p in (repo / "state" / "sizings").iterdir()] == ["2026-10-29-split-gate.yaml"]


def test_each_slice_cites_its_own_month_dir_plan_path(repo):
    _put(repo, RESEARCH)
    split = gate(repo, REL, writes=["docs/a.md"]).halt["split"]
    for key in ("research", "build"):
        rel = split[key]["sizing"]
        doc = yaml.safe_load((repo / rel).read_text(encoding="utf-8"))
        stem = rel.rsplit("/", 1)[-1][: -len(".yaml")]
        assert doc["plan"] == f"docs/plans/2026-10/{stem}.md"
    build = yaml.safe_load((repo / split["build"]["sizing"]).read_text(encoding="utf-8"))
    assert build["route"] == "spec-dispatch"


def test_a_parent_plan_edge_is_kept_on_both_slices(repo):
    _put(repo, RESEARCH)
    doc = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    doc["plan"] = "docs/plans/2026-10/2026-10-29-parent.md"
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    split = gate(repo, REL, writes=["docs/a.md"]).halt["split"]
    for key in ("research", "build"):
        got = yaml.safe_load((repo / split[key]["sizing"]).read_text(encoding="utf-8"))
        assert got["plan"] == "docs/plans/2026-10/2026-10-29-parent.md"


SHA = "c" * 40


def _status(repo, run_id):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    p = repo / contract.status_rel(run_id)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _refire(repo, split, status):
    stem = split["research"]["sizing"].rsplit("/", 1)[-1][: -len(".yaml")]
    rid = f"warp-{stem}-20261104T010000-bbbbbb"
    d = repo / "state" / "warp" / rid
    d.mkdir(parents=True)
    record = {"status": status, "sha": SHA, "sizing_rel": split["research"]["sizing"]}
    (d / "halted.json").write_text(json.dumps(record), encoding="utf-8")
    # A hand-written record is not in the sizing's run index; drop the index so the next lookup rescans.
    shutil.rmtree(halted_run._bound_dir(repo, split["research"]["sizing"]), ignore_errors=True)
    return rid


def test_gating_the_build_slice_credits_the_research_slice_a_landed_refire_ran(repo):
    _put(repo, RESEARCH)
    split = gate(repo, REL, writes=["docs/a.md"]).halt["split"]
    _refire(repo, split, "landed")
    assert (_status(repo, split["research"]["run_id"]) or {}).get("status") != "landed"
    _handler({"sizing_path": split["build"]["sizing"]}, repo)
    got = _status(repo, split["research"]["run_id"])
    assert got["status"] == "landed" and got["sha"] == SHA and got["parent_id"] == split["parent_id"]


def test_a_refire_that_did_not_land_credits_nothing(repo):
    _put(repo, RESEARCH)
    split = gate(repo, REL, writes=["docs/a.md"]).halt["split"]
    before = _status(repo, split["research"]["run_id"])
    _refire(repo, split, "halted")
    _handler({"sizing_path": split["build"]["sizing"]}, repo)
    assert _status(repo, split["research"]["run_id"]) == before
