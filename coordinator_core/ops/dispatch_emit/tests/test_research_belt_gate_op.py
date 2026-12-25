"""dispatch.research_belt_gate: typed halts, derived insufficiency, merge and write of the run-level files."""
from __future__ import annotations

import json
import os
from contextlib import nullcontext
from pathlib import Path

import pytest
import yaml

from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

RUN = "warp-2026-11-30-belt-aaaaaa"
SIZING = "state/sizings/2026-11/s.yaml"
HOLO = "game-dev:ue-corpus-checker"
# trap: the publish transform keeps this exact quoted name but renames it inside a longer string
UE_ADDON = "project-rag-ue-addon"
ADDON = f"{UE_ADDON}:ue-research-belt"
_REAL_SEARCH_BASES = gate._search_bases


def _block(confidence="high", gaps='""', sources=True, method=True):
    src = "sources:\n  - {corpus_path: corpus/knowledge/a.md, title: A}\n" if sources else "sources: []\n"
    meth = "recommended_method: do the thing\n" if method else ""
    return f"```yaml\ndecision: d\n{meth}{src}confidence: {confidence}\ngaps: {gaps}\n```\n"


def _basis(decisions=(("D1", "high"),), commissions=(), verdict=None, blocks=None, overall="high"):
    low = any(c == "low" for _, c in decisions)
    verdict = verdict or ("INSUFFICIENT" if (low or commissions) else "SUFFICIENT")
    front = f"---\nverdict: {verdict}\ndecisions:\n"
    front += "".join(f"  - {{id: {i}, decision: d, confidence: {c}}}\n" for i, c in decisions)
    front += f"overall_confidence: {overall}\n"
    front += "research_commissions: []\n" if not commissions else "research_commissions:\n" + "".join(
        f"  - {{id: {g}, decision_id: {d}, question: q, why_insufficient: w, sources_tried: [a], suggested_sources: [b]}}\n"
        for g, d in commissions)
    front += "---\n\n"
    body = ""
    for i, c in decisions:
        body += f"## {i} - title\n\n" + (blocks or {}).get(i, _block(c, gaps="thin" if c == "low" else '""')) + "\n"
    return front + body


def _found(agent=HOLO, sizing=SIZING, findings=True, thin=False):
    return {
        "schema": "research-found-material", "schema_version": 1, "producer": agent, "sizing": sizing,
        "findings": [{"topic": "t", "tool": "x", "query": "q", "cite": "c", "summary": "s"}] if findings else [],
        "thin_corpus": [{"topic": "t", "owner": "o", "note": "n"}] if thin else [],
    }


def _put(root: Path, plugin: str, *, found=None, basis=None, raw_found=None):
    d = root / "state" / "warp" / RUN / "pre-planning" / plugin
    d.mkdir(parents=True, exist_ok=True)
    if found is not None or raw_found is not None:
        (d / "research-found-material.json").write_text(raw_found if raw_found is not None else json.dumps(found))
    if basis is not None:
        (d / "corpus-basis.md").write_text(basis)


def _provider(plugin="game-dev", agent=HOLO, missing=False):
    return {"plugin": plugin, "agent_type": agent, "missing": missing}


def _run(root, providers, slot="pre-planning", **over):
    params = {"run_id": RUN, "slot": slot, "sizing": SIZING, "providers": providers, **over}
    return gate._handler(params, repo_root=root)


def _run_dir(root):
    return root / "state" / "warp" / RUN


def _flagged(out, *ids):
    """Assert `out` is an ok reply flagging exactly `ids` as unanswered (no halt, no open commissions)."""
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert out["flag_cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP and ac.BELT_COMMISSIONS_UNANSWERED in out["flag"], out
    assert [u["id"] for u in out["unanswered"]] == list(ids), out
    assert out["commissions"] == [] and out["gap_ids"] == []
    return out


def test_good_single_provider_is_ok_and_prefixes_its_ids(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["decision_ids"] == ["game-dev/D1"] and out["low_confidence_ids"] == [] and out["gap_ids"] == []
    base = _run_dir(tmp_path)
    assert list(gate._check_basis((base / "corpus-basis.md").read_bytes())["sections"]) == ["game-dev/D1"]
    assert (base / "research-found-material.json").read_bytes() == (
        base / "pre-planning/game-dev/research-found-material.json").read_bytes()


def test_engine_common_dir_root_resolves_to_the_worktree(tmp_path):
    (tmp_path / ".git").mkdir()
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path / ".git", [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()


def test_a_worktree_root_with_a_gitdir_pointer_file_is_used_as_is(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/w\n")
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok"
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()
    assert not (tmp_path.parent / "state").exists()


def test_a_root_with_no_git_entry_is_used_as_is_not_refused(tmp_path):
    assert not (tmp_path / ".git").exists()
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok"
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()


def test_missing_agent_halts_agent_missing_before_reading_files(tmp_path):
    out = _run(tmp_path, [_provider(missing=True)])
    assert (out["verdict"], out["cause"], out["plugin"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_AGENT_MISSING, "game-dev")
    assert not _run_dir(tmp_path).exists()


def test_no_providers_is_ok_and_writes_nothing(tmp_path):
    for slot in ("pre-planning", "end-of-run"):
        assert _run(tmp_path, [], slot=slot)["verdict"] == "ok"
    assert not _run_dir(tmp_path).exists()


def _journal_session(tmp_path, monkeypatch, labels):
    """A Claude session dir with one Workflow journal holding `started` events for `labels`; run-stage.json names the session."""
    projects = tmp_path / "claude-home" / "projects"
    wf = projects / "slug" / "sess-1" / "subagents" / "workflows" / "wf_abc"
    wf.mkdir(parents=True)
    events = [{"type": "started", "agentId": f"a{i}", "label": label} for i, label in enumerate(labels)]
    (wf / "journal.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects.parent))
    _run_dir(tmp_path).mkdir(parents=True, exist_ok=True)
    (_run_dir(tmp_path) / "run-stage.json").write_text(json.dumps({"session_id": "sess-1"}))


def test_gate_before_provider_dispatch_halts_naming_the_undispatched_provider(tmp_path, monkeypatch):
    _journal_session(tmp_path, monkeypatch, ["pre-planning:other-plugin"])
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == ac.HALT_RESEARCH_BELT and out["plugin"] == "game-dev"
    assert out["cause"] != ac.BELT_CAUSE_OUTPUT_MISSING
    assert "never dispatched" in out["message"] and "pre-planning:game-dev" in out["message"]
    assert "re-fire the pre-planning leg" in out["remedy"]


def test_dispatched_provider_with_no_output_degrades_to_found_missing(tmp_path, monkeypatch):
    _journal_session(tmp_path, monkeypatch, ["pre-planning:game-dev"])
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and [x["cause"] for x in out["skipped"]] == [ac.BELT_SKIP_FOUND_MISSING]


def test_an_unlocatable_journal_is_not_undispatched(tmp_path, monkeypatch):
    _journal_session(tmp_path, monkeypatch, ["pre-planning:other-plugin"])
    (_run_dir(tmp_path) / "run-stage.json").write_text(json.dumps({"session_id": "no-such-session"}))
    assert [x["cause"] for x in _run(tmp_path, [_provider()])["skipped"]] == [ac.BELT_SKIP_FOUND_MISSING]


def test_a_missing_run_locate_helper_is_not_undispatched(tmp_path, monkeypatch):
    from coordinator_core.usage import run_locate

    _journal_session(tmp_path, monkeypatch, ["pre-planning:other-plugin"])
    monkeypatch.delattr(run_locate, "_run_floor")
    assert [x["cause"] for x in _run(tmp_path, [_provider()])["skipped"]] == [ac.BELT_SKIP_FOUND_MISSING]


def test_a_missing_found_file_is_a_found_missing_skip_with_a_thin_row_and_no_halt_marker(tmp_path, monkeypatch):
    marks = []
    monkeypatch.setattr(gate, "mark_halted", lambda *a, **k: marks.append(a))
    _put(tmp_path, "game-dev", basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None and not marks
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", "found_missing")]
    assert "game-dev" in out["skipped"][0]["message"]
    assert [(r["plugin"], r["owner"]) for r in out["thin"]] == [("game-dev", "game-dev")]
    assert ac.BELT_SKIP_FOUND_MISSING == "found_missing" and ac.BELT_SKIP_FOUND_MISSING not in ac.BELT_CAUSES
    assert ac.BELT_SKIP_COMMISSION_UNANSWERED == "commission_unanswered"
    assert ac.BELT_SKIP_COMMISSION_UNANSWERED not in ac.BELT_CAUSES
    provider_dir = _run_dir(tmp_path) / "pre-planning" / "game-dev"
    assert not (provider_dir / "research-found-material.json").exists()


def test_a_missing_provider_directory_is_the_same_skip_and_the_merged_found_file_validates(tmp_path):
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and [s["cause"] for s in out["skipped"]] == ["found_missing"]
    merged = (_run_dir(tmp_path) / "research-found-material.json").read_bytes()
    doc = gate._check_found(merged, HOLO, SIZING, tmp_path)
    assert doc["findings"] == [] and doc["thin_corpus"][0]["owner"] == "game-dev"
    assert not (_run_dir(tmp_path) / "pre-planning" / "game-dev").exists()


def test_a_missing_file_beside_a_good_provider_merges_and_validates(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider(), _provider("rag", ADDON)])
    assert out["verdict"] == "ok" and [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("rag", "found_missing")]
    merged = (_run_dir(tmp_path) / "research-found-material.json").read_bytes()
    assert len(gate._check_found(merged, gate.MERGE_PRODUCER, SIZING, tmp_path)["thin_corpus"]) == 1


def _open_gap(root, found=None, plugin="game-dev"):
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    _put(root, plugin, found=found if found is not None else _found(), basis=gap)


def _folded(out, root, plugin="game-dev"):
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert any(r["topic"] == f"{plugin}/G1" and r["plugin"] == plugin and "commission_unanswered" in r["note"] for r in out["thin"])
    assert [(s["plugin"], s["cause"]) for s in out["skipped"] if s["cause"] == "commission_unanswered"] == [(plugin, "commission_unanswered")]
    assert out["commissions"] == [] and out["gap_ids"] == []
    merged = (_run_dir(root) / "research-found-material.json").read_bytes()
    gate._check_found(merged, HOLO if plugin == "game-dev" else ADDON, SIZING, root)


@pytest.mark.parametrize("answers", [False, True])
def test_open_commissions_over_a_rag_degraded_found_file_with_a_basis_fold_to_thin_rows(tmp_path, answers):
    _open_gap(tmp_path, {**_found(), "rag_degraded": "census_in_progress_retry"})
    _folded(_run(tmp_path, [_provider()], answers=answers), tmp_path)


@pytest.mark.parametrize("answers", [False, True])
def test_open_commissions_over_an_empty_corpus_fold_to_thin_rows(tmp_path, answers):
    _open_gap(tmp_path, _found(findings=False, thin=True))
    _folded(_run(tmp_path, [_provider()], answers=answers), tmp_path)


@pytest.mark.parametrize("answers", [False, True])
def test_open_commissions_beside_a_found_missing_provider_fold_to_thin_rows(tmp_path, answers):
    _open_gap(tmp_path)
    out = _run(tmp_path, [_provider(), _provider("rag", ADDON)], answers=answers)
    assert out["verdict"] == "ok", out
    assert {s["cause"] for s in out["skipped"]} == {"found_missing", "commission_unanswered"}
    assert any(r["topic"] == "game-dev/G1" for r in out["thin"])


def test_a_healthy_corpus_with_open_commissions_replies_research_leg_then_flags_them_unanswered(tmp_path):
    _open_gap(tmp_path)
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")


def test_a_degraded_corpus_with_an_answered_commission_publishes_the_answer(tmp_path):
    _open_gap(tmp_path, {**_found(), "rag_degraded": "x"})
    _answer(tmp_path, "game-dev/G1")
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["answered_ids"] == ["game-dev/G1"]
    assert not [s for s in out["skipped"] if s["cause"] == "commission_unanswered"]


@pytest.mark.parametrize("raw", ["", "not json", "[]", json.dumps({**_found(), "extra": 1}),
                                 json.dumps(_found(agent="other:agent")),
                                 json.dumps(_found(sizing="state/sizings/other.yaml")),
                                 json.dumps({**_found(), "schema_version": True})])
def test_bad_json_is_output_malformed(tmp_path, raw):
    _put(tmp_path, "game-dev", raw_found=raw, basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED, out
    assert not (_run_dir(tmp_path) / "research-found-material.json").exists()


def test_sizing_compares_repo_relative_with_forward_slashes(tmp_path):
    abs_sizing = str(tmp_path / "state" / "sizings" / "2026-11" / "s.yaml")
    _put(tmp_path, "game-dev", found=_found(sizing=abs_sizing.replace("/", "\\")), basis=_basis())
    assert _run(tmp_path, [_provider()], sizing="./" + SIZING)["verdict"] == "ok"


def test_json_with_no_findings_and_no_thin_corpus_is_ok(tmp_path):
    _put(tmp_path, "game-dev", found=_found(findings=False), basis=_empty_basis())
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"


def test_thin_only_json_is_accepted_and_thin_is_routed_not_halted(tmp_path):
    _put(tmp_path, "game-dev", found=_found(findings=False, thin=True), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["thin"][0]["owner"] == "o" and out["thin"][0]["plugin"] == "game-dev"


@pytest.mark.parametrize("basis", [
    "", "no front matter",
    _basis(verdict="SUFFICIENT", decisions=(("D1", "low"),)),
    _basis(verdict="INSUFFICIENT"),
    _basis(commissions=(("G1", "D1"),), verdict="SUFFICIENT"),
    _basis(blocks={"D1": _block("high", sources=False)}),
    _basis(blocks={"D1": _block("high", method=False)}),
    _basis(blocks={"D1": _block("med")}),
    _basis(decisions=(("D1", "low"),), blocks={"D1": _block("low", gaps='""')}),
    _basis(blocks={"D1": "no fence\n"}),
    _basis().replace("## D1 - title", "## D2 - title"),
])
def test_bad_basis_is_output_malformed(tmp_path, basis):
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


_D4_METHOD = "Not answered from research. Engine fact only: SListView<ItemType> ..."


def test_unquoted_colon_space_method_is_read_as_the_full_text(tmp_path):
    block = _block().replace("recommended_method: do the thing", f"recommended_method: {_D4_METHOD}")
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(blocks={"D1": block}))
    out = _run(tmp_path, [_provider()])
    assert out.get("cause") != ac.BELT_CAUSE_OUTPUT_MALFORMED, out
    assert out["verdict"] == "ok"
    sections = gate._check_basis((tmp_path / "state/warp" / RUN / "pre-planning/game-dev/corpus-basis.md").read_bytes())
    assert _D4_METHOD in sections["sections"]["D1"][1]
    problems: list[str] = []
    gate._check_section("D1", "high", block, problems)
    assert problems == []
    quoted = gate._quote_free_text_scalars(f"recommended_method: {_D4_METHOD}")
    assert yaml.safe_load(quoted)["recommended_method"] == _D4_METHOD


def test_unquoted_colon_space_still_fails_when_the_block_is_otherwise_bad(tmp_path):
    block = _block(sources=False).replace("recommended_method: do the thing", f"recommended_method: {_D4_METHOD}")
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(blocks={"D1": block}))
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED
    problems: list[str] = []
    gate._check_section("D1", "high", "```yaml\ndecision: d\nsources: [unclosed\n```\n", problems)
    assert "does not parse" in problems[0]


def _empty_basis(verdict="SUFFICIENT", commissions="[]"):
    return (f"---\nverdict: {verdict}\ndecisions: []\n"
            f"overall_confidence: high\nresearch_commissions: {commissions}\n---\n\nbody\n")


def test_empty_decisions_under_sufficient_with_no_other_field_is_ok(tmp_path):
    text = _empty_basis()
    assert gate._check_basis(text.encode())["sections"] == {}
    _put(tmp_path, "game-dev", found=_found(), basis=text)
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"


@pytest.mark.parametrize("basis", [
    _empty_basis(verdict="INSUFFICIENT"),
    _empty_basis(commissions="[{id: G1, question: q}]"),
    _empty_basis().replace("decisions: []", "decisions:"),
    _empty_basis().replace("decisions: []", "decisions: x"),
])
def test_empty_decisions_stay_malformed_where_the_verdict_or_shape_is_wrong(tmp_path, basis):
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def _gap(root: Path, sources: str = "[b]") -> None:
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    _put(root, "game-dev", found=_found(), basis=gap.replace("suggested_sources: [b]", f"suggested_sources: {sources}"))


def _answer(root: Path, cid: str, **over) -> Path:
    doc = {"schema": "research-answer", "commission_id": cid, "answer": "use XPBD", "cites": ["https://e.com/x"], **over}
    path = _run_dir(root) / "pre-planning" / "research-leg" / (cid.replace("/", "__") + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


def test_a_building_run_gap_replies_research_leg_with_its_commissions_and_writes_nothing(tmp_path):
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == gate.VERDICT_RESEARCH_LEG == "research_leg" and out["cause"] is None
    assert out["low_confidence_ids"] == ["game-dev/D2"] and out["gap_ids"] == ["game-dev/G1"]
    assert out["commissions"][0]["decision_id"] == "game-dev/D2" and out["commissions"][0]["question"] == "q"
    assert out["decision_ids"] == ["game-dev/D1", "game-dev/D2"]
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_a_research_leg_reply_clears_a_prior_fires_answer_so_an_unanswering_specialist_is_flagged(tmp_path):
    _gap(tmp_path)
    stale = _answer(tmp_path, "game-dev/G1")
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    assert not stale.exists()
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")
    _answer(tmp_path, "game-dev/G1")
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"


def test_a_low_id_no_commission_names_gets_a_grounding_commission(tmp_path):
    blocks = {"D2": _block("low", gaps="project_health census_in_progress_retry 0/0")}
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), blocks=blocks)
    _put(tmp_path, "game-dev", found=_found(), basis=basis.replace("research_commissions: []", "research_commissions: [{id: G9, question: q}]"))
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg"
    ground = [c for c in out["commissions"] if c["id"] == "game-dev/ground-D2"]
    assert len(ground) == 1 and ground[0]["decision_id"] == "game-dev/D2" and ground[0]["plugin"] == "game-dev"
    assert ground[0]["question"] == "Ground decision game-dev/D2: project_health census_in_progress_retry 0/0"
    assert "game-dev/G9" in out["gap_ids"] and "game-dev/ground-D2" in out["gap_ids"]


def test_a_commission_covered_low_id_gets_no_grounding_row(tmp_path):
    _gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert [c["id"] for c in out["commissions"]] == ["game-dev/G1"]


def test_a_cross_cutting_commission_alone_is_a_research_leg(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(commissions=(("G1", "null"),)))
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"]


@pytest.fixture(autouse=True)
def _no_host_bases(monkeypatch):
    monkeypatch.setattr(gate, "_search_bases", lambda: gate._Bases())


def _carried_ok(out, cid="game-dev/G1"):
    assert out["verdict"] == "ok" and out["cause"] is None and [c["id"] for c in out["carried"]] == [cid]
    return out["carried"][0]


def _sources_text(root):
    text = (_run_dir(root) / "corpus-basis.md").read_text()
    return text[text.index("## Commission sources"):]


def _context(root, paths="", notes=""):
    sizing = root / SIZING
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text(yaml.safe_dump({"em_analysis": {"em_context_paths": paths}}))
    (_run_dir(root)).mkdir(parents=True, exist_ok=True)
    (_run_dir(root) / "requirements.md").write_text(f"# Req\n\n## R1\n\ndocs/other/x.md\n\n## Revise notes (EM)\n\n{notes}\n\n## Tail\n\ndocs/tail/t.md\n")


def _prose_gap(root, question="how should we shape the thing", sources="[b]"):
    _gap(root, sources)
    path = _run_dir(root) / "pre-planning/game-dev/corpus-basis.md"
    path.write_text(path.read_text().replace("question: q,", f"question: '{question}',"))


def test_a_build_run_whose_commission_names_a_url_is_ok_and_hands_the_source_on(tmp_path):
    _gap(tmp_path, "[https://e.com/doc]")
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["sources"] == ["https://e.com/doc"] and row["via"] == "reachable"
    assert "- https://e.com/doc" in _sources_text(tmp_path) and "game-dev/G1" in _sources_text(tmp_path)
    assert not (_run_dir(tmp_path) / "pre-planning/research-leg").exists()


def test_a_build_run_whose_commission_names_an_existing_path_is_ok(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("x")
    _gap(tmp_path, "[docs/a.md:12]")
    assert _carried_ok(_run(tmp_path, [_provider()]))["sources"] == ["docs/a.md:12"]


def test_a_build_run_whose_commission_names_a_corpus_band_or_engine_source_path_is_ok(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    (engine / "Source").mkdir(parents=True)
    (engine / "Source/x.h").write_text("x")
    monkeypatch.setattr(gate, "_search_bases", lambda: gate._Bases((engine,), frozenset({"ue-source"})))
    _gap(tmp_path, "[ue-source_cpp]")
    assert _carried_ok(_run(tmp_path, [_provider()]))["sources"] == ["ue-source_cpp"]
    _gap(tmp_path, "[Source/x.h:3]")
    assert _carried_ok(_run(tmp_path, [_provider()]))["sources"] == ["Source/x.h:3"]


def test_a_commission_citing_a_run_context_path_is_ok_and_carries_it(tmp_path):
    _context(tmp_path, paths="docs/ctx/spec.md\n")
    _prose_gap(tmp_path, question="what does docs/ctx/spec.md:40 require")
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["via"] == "context" and row["sources"] == ["docs/ctx/spec.md"]
    assert "- docs/ctx/spec.md" in _sources_text(tmp_path)


def test_a_commission_citing_a_path_under_a_context_directory_is_ok(tmp_path):
    _context(tmp_path, paths="docs/ctx/\n")
    _prose_gap(tmp_path, question="read docs/ctx/sub/a.md first")
    assert _carried_ok(_run(tmp_path, [_provider()]))["via"] == "context"


def test_a_commission_citing_a_revise_note_source_is_ok(tmp_path):
    _context(tmp_path, notes="the spec lives at docs/notes/spec.md, use it")
    _prose_gap(tmp_path, question="per docs/notes/spec.md, what shape")
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["via"] == "revise_notes" and row["sources"] == ["docs/notes/spec.md"]


def test_a_prose_only_commission_still_gaps_with_context_and_notes_present(tmp_path):
    _context(tmp_path, paths="docs/ctx/spec.md", notes="see docs/notes/spec.md")
    _prose_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["carried"] == [] and out["gap_ids"] == ["game-dev/G1"]
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")


def test_a_source_outside_the_context_list_and_the_revise_notes_section_is_not_an_answer(tmp_path):
    _context(tmp_path, paths="docs/ctx/spec.md", notes="nothing here")
    _prose_gap(tmp_path, question="see docs/other/x.md and docs/tail/t.md and docs/ctx/spec.mdx")
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"


def test_a_missing_sizing_or_requirements_file_leaves_a_prose_commission_gapped(tmp_path):
    _prose_gap(tmp_path, question="see docs/ctx/spec.md")
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"


def test_a_mixed_run_sends_only_the_unsourced_commission_to_the_research_leg(tmp_path):
    basis = _basis(decisions=(("D1", "low"), ("D2", "low")), commissions=(("G1", "D1"), ("G2", "D2")))
    basis = basis.replace("suggested_sources: [b]", "suggested_sources: [https://e.com/a]", 1)
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G2"]
    assert [c["id"] for c in out["carried"]] == ["game-dev/G1"]
    _answer(tmp_path, "game-dev/G2")
    done = _run(tmp_path, [_provider()], answers=True)
    assert done["verdict"] == "ok" and done["answered_ids"] == ["game-dev/G2"] and [c["id"] for c in done["carried"]] == ["game-dev/G1"]
    text = (_run_dir(tmp_path) / "corpus-basis.md").read_text()
    assert "## Research answers" in text and "## Commission sources" in text


def test_a_low_decision_with_no_commission_is_not_covered_by_a_carried_commission_elsewhere(tmp_path):
    blocks = {"D2": _block("low", gaps="thin")}
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), blocks=blocks)
    basis = basis.replace("research_commissions: []", "research_commissions: [{id: G9, question: q, suggested_sources: [https://e.com/a]}]")
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/ground-D2"]


def test_answers_merge_a_research_answers_section_and_reply_ok(tmp_path):
    _gap(tmp_path)
    _answer(tmp_path, "game-dev/G1", cites=["https://e.com/x", "corpus/a.md"])
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["answered_ids"] == ["game-dev/G1"]
    assert out["answers_dir"] == f"state/warp/{RUN}/pre-planning/research-leg"
    text = (_run_dir(tmp_path) / "corpus-basis.md").read_text()
    section = text[text.index("## Research answers"):]
    assert "game-dev/G1" in section and "use XPBD" in section and "- corpus/a.md" in section
    assert list(gate._check_basis(text.encode())["sections"]) == ["game-dev/D1", "game-dev/D2"]


def test_a_grounding_commission_is_answered_through_its_own_file(tmp_path):
    basis = _basis(decisions=(("D1", "low"),))
    _put(tmp_path, "game-dev", found=_found(), basis=basis.replace("research_commissions: []", "research_commissions: [{id: G9, question: q}]"))
    _answer(tmp_path, "game-dev/G9")
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/ground-D1")
    _answer(tmp_path, "game-dev/ground-D1")
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["answered_ids"] == ["game-dev/G9", "game-dev/ground-D1"]


def test_a_missing_answer_is_flagged_naming_the_id_and_recorded_in_the_published_basis(tmp_path):
    _gap(tmp_path)
    out = _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")
    assert "game-dev/G1" in out["flag"] and out["next_action"]
    assert out["unanswered"][0]["plugin"] == "game-dev"
    text = (_run_dir(tmp_path) / "corpus-basis.md").read_text()
    assert "## Unanswered commissions" in text and "### game-dev/G1" in text
    assert "## Research answers" not in text
    assert list(gate._check_basis(text.encode())["sections"]) == ["game-dev/D1", "game-dev/D2"]


@pytest.mark.parametrize("over", [
    {"schema": "other"}, {"commission_id": "game-dev/G2"}, {"answer": "  "}, {"answer": 3}, {"cites": []},
    {"cites": [" "]}, {"cites": "https://e.com"}, {"cites": [1]},
])
def test_an_invalid_answer_counts_as_unanswered(tmp_path, over):
    _gap(tmp_path)
    _answer(tmp_path, "game-dev/G1", **over)
    out = _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")
    assert "## Research answers" not in (_run_dir(tmp_path) / "corpus-basis.md").read_text()


def test_a_bare_id_answer_in_the_commissions_own_file_is_accepted_at_default_arguments(tmp_path):
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    _put(tmp_path, "project-rag-ue-addon", found=_found(), basis=basis)
    prov = _provider("project-rag-ue-addon")
    _answer(tmp_path, f"{UE_ADDON}/G1", commission_id="G1")
    out = _run(tmp_path, [prov], answers=True)
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["answered_ids"] == [f"{UE_ADDON}/G1"]


def test_a_bare_id_in_a_file_for_a_different_commission_is_still_rejected(tmp_path):
    _gap(tmp_path)
    _answer(tmp_path, "game-dev/G1", commission_id="G2")
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")


def test_a_non_json_answer_counts_as_unanswered(tmp_path):
    _gap(tmp_path)
    _answer(tmp_path, "game-dev/G1").write_text("{not json")
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")


def _asked(root: Path, questions: dict, run: str = RUN) -> None:
    """One provider basis whose commissions are `{id: question}`, each on its own low decision."""
    decisions = tuple((f"D{i}", "low") for i in range(1, len(questions) + 1))
    basis = _basis(decisions=decisions, commissions=tuple((g, f"D{i}") for i, g in enumerate(questions, 1)))
    for g, q in questions.items():
        basis = basis.replace(f"{{id: {g}, decision_id:", f"{{id: {g}, question: {q!r}, decision_id:", 1)
    basis = basis.replace("question: q, ", "")
    d = root / "state" / "warp" / run / "pre-planning" / "game-dev"
    d.mkdir(parents=True, exist_ok=True)
    (d / "research-found-material.json").write_text(json.dumps(_found()))
    (d / "corpus-basis.md").write_text(basis)


def test_a_renumbered_pass_never_reads_an_answer_filed_for_another_question(tmp_path):
    _asked(tmp_path, {"G1": "skin and iris binding"})
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    _answer(tmp_path, "game-dev/G1", answer="bind the skin and iris")
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"
    _asked(tmp_path, {"G1": "head checks adjudication", "G2": "skin and iris binding"})
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")
    assert not (_run_dir(tmp_path) / "pre-planning" / "research-leg" / "game-dev__G1.json").exists()
    _answer(tmp_path, "game-dev/G1", answer="adjudicate head_checks by vote")
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["answered_ids"] == ["game-dev/G1", "game-dev/G2"]
    section = (_run_dir(tmp_path) / "corpus-basis.md").read_text().split("## Research answers")[1]
    g1, g2 = section.split("### game-dev/G2")
    assert "head_checks by vote" in g1 and "skin and iris" in g2


def test_a_refire_reuses_its_lineage_answers_by_question_and_asks_nothing(tmp_path):
    _asked(tmp_path, {"G1": "skin and iris binding"})
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    _answer(tmp_path, "game-dev/G1")
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"
    refire = RUN + "-refire"
    (tmp_path / "state" / "warp" / refire).mkdir(parents=True)
    (tmp_path / "state" / "warp" / refire / "run.json").write_text(json.dumps({"resumed_from": RUN}))
    _asked(tmp_path, {"G1": "head checks adjudication", "G3": "Skin and  iris binding"}, run=refire)
    out = gate._handler({"run_id": refire, "slot": "pre-planning", "sizing": SIZING, "providers": [_provider()]}, repo_root=tmp_path)
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"]


def _point_forward(root: Path, link: dict, child: str) -> None:
    """Stamp `child` as a successor on each parent `link` names, as `requirements_ledger.start` does."""
    for key in ("resumed_from", "adopted_from", "supersedes"):
        value = link.get(key)
        for parent in value if isinstance(value, list) else [value]:
            if isinstance(parent, str) and parent != "warp-2026-11-30-other-bbbbbb":
                pdir = root / "state" / "warp" / parent
                pdir.mkdir(parents=True, exist_ok=True)
                prior = json.loads((pdir / "run.json").read_text()) if (pdir / "run.json").is_file() else {}
                prior["successor_runs"] = [*prior.get("successor_runs", []), child]
                (pdir / "run.json").write_text(json.dumps(prior))


def _child_answers(root: Path, child: str, link: dict) -> None:
    """File the parent's issued question answered on run `child`, whose run.json carries `link`."""
    key = gate._issued(_run_dir(root))["game-dev/G1"]
    cdir = root / "state" / "warp" / child
    (cdir / "pre-planning" / "research-leg" / "by-question").mkdir(parents=True)
    (cdir / "run.json").write_text(json.dumps(link))
    _point_forward(root, link, child)
    doc = {"schema": "research-answer", "commission_id": "game-dev/G1", "answer": "use XPBD", "cites": ["https://e.com/x"]}
    (cdir / "pre-planning" / "research-leg" / "by-question" / f"{key}.json").write_text(json.dumps(doc))


def test_a_commission_answered_on_a_child_run_is_satisfied_when_the_refire_resolves_to_the_parent(tmp_path):
    _asked(tmp_path, {"G1": "skin and iris binding"})
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    assert gate.issued_commissions_answered(_run_dir(tmp_path), tmp_path, SIZING) is False
    _child_answers(tmp_path, RUN + "-child", {"resumed_from": RUN})
    assert gate.issued_commissions_answered(_run_dir(tmp_path), tmp_path, SIZING) is True
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"


def test_a_grandchild_answer_reaches_the_parent_and_an_unlinked_run_answer_is_ignored(tmp_path):
    _asked(tmp_path, {"G1": "skin and iris binding"})
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    (tmp_path / "state" / "warp" / (RUN + "-child")).mkdir(parents=True)
    (tmp_path / "state" / "warp" / (RUN + "-child") / "run.json").write_text(json.dumps({"adopted_from": RUN}))
    _point_forward(tmp_path, {"adopted_from": RUN}, RUN + "-child")
    _child_answers(tmp_path, RUN + "-stranger", {"resumed_from": "warp-2026-11-30-other-bbbbbb"})
    assert gate.issued_commissions_answered(_run_dir(tmp_path), tmp_path, SIZING) is False
    _child_answers(tmp_path, RUN + "-grandchild", {"supersedes": [RUN + "-child"]})
    assert gate.issued_commissions_answered(_run_dir(tmp_path), tmp_path, SIZING) is True


def test_descendant_search_is_cycle_safe(tmp_path):
    for a, b in ((RUN, RUN + "-x"), (RUN + "-x", RUN)):
        (tmp_path / "state" / "warp" / a).mkdir(parents=True, exist_ok=True)
        (tmp_path / "state" / "warp" / a / "run.json").write_text(json.dumps({"successor_runs": [b]}))
    assert gate._descendant_runs(_run_dir(tmp_path), tmp_path) == [RUN + "-x"]


def test_a_halted_marker_successor_and_superseded_by_are_followed(tmp_path):
    base = tmp_path / "state" / "warp"
    (base / RUN).mkdir(parents=True)
    (base / RUN / "halted.json").write_text(json.dumps({"superseded_evidence": {"kind": "superseded-by-refire", "successor": RUN + "-a"}}))
    (base / (RUN + "-a")).mkdir()
    (base / (RUN + "-a") / "halted.json").write_text(json.dumps({"superseded_by": RUN + "-b"}))
    assert gate._descendant_runs(_run_dir(tmp_path), tmp_path) == [RUN + "-a", RUN + "-b"]


def test_start_stamps_the_forward_pointer_the_descendant_search_follows(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    rl.start(tmp_path, RUN)
    rl.start(tmp_path, RUN + "-child", resumed_from=RUN)
    assert gate._descendant_runs(_run_dir(tmp_path), tmp_path) == [RUN + "-child"]
    rl.start(tmp_path, RUN)
    assert gate._descendant_runs(_run_dir(tmp_path), tmp_path) == [RUN + "-child"]


def test_descendant_search_cost_is_independent_of_the_run_dir_corpus(tmp_path):
    import time

    base = tmp_path / "state" / "warp"
    for i in range(3000):
        d = base / f"warp-2026-11-30-decoy-{i:06d}"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps({"resumed_from": f"warp-2026-11-30-decoy-{i + 1:06d}"}))
    _point_forward(tmp_path, {"resumed_from": RUN}, RUN + "-child")
    t0 = time.process_time()
    for _ in range(20):
        found = gate._descendant_runs(_run_dir(tmp_path), tmp_path)
    assert found == [RUN + "-child"]
    assert time.process_time() - t0 < 0.1


def test_answer_dirs_cost_is_independent_of_the_run_dir_corpus(tmp_path, monkeypatch):
    import time

    base = tmp_path / "state" / "warp"
    earlier = "warp-2026-11-30-s-20261101T000000-cccccc"
    _sizing_link(tmp_path, RUN)
    _sizing_link(tmp_path, earlier)
    _point_forward(tmp_path, {"resumed_from": RUN}, RUN + "-child")
    for i in range(3000):
        d = base / f"warp-2026-11-30-s-decoy-{i:06d}"
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/other.yaml"}))
    gate._answer_dirs(_run_dir(tmp_path), tmp_path, DSIZING)
    touched: list[str] = []
    real_scandir, real_stat, real_listdir = os.scandir, os.stat, os.listdir

    def spy(real):
        def wrapped(path=".", *a, **kw):
            touched.append(os.fspath(path))
            return real(path, *a, **kw)
        return wrapped

    monkeypatch.setattr(os, "scandir", spy(real_scandir))
    monkeypatch.setattr(gate, "scandir", spy(real_scandir))
    monkeypatch.setattr(os, "stat", spy(real_stat))
    monkeypatch.setattr(os, "listdir", spy(real_listdir))
    t0 = time.process_time()
    dirs = gate._answer_dirs(_run_dir(tmp_path), tmp_path, DSIZING)
    spent = time.process_time() - t0
    monkeypatch.undo()
    assert (base / (RUN + "-child") / gate.ANSWERS_DIR) in dirs and (base / earlier / gate.ANSWERS_DIR) in dirs
    assert not any("decoy" in p for p in touched) and not any("decoy" in str(d) for d in dirs)
    assert os.fspath(base) not in touched and spent < 0.2


def test_an_unsafe_commission_id_is_unanswered_and_its_path_is_never_built(tmp_path):
    for bad in ("game-dev/a b", "game-dev\\..\\x", "game-dev/a:b", ".."):
        assert gate._answer_path(_run_dir(tmp_path), bad) is None, bad
    assert gate._answer_path(_run_dir(tmp_path), "game-dev/G1") == _run_dir(tmp_path) / "pre-planning/research-leg/game-dev__G1.json"


def test_answers_true_on_a_run_with_no_gap_is_plain_ok(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and "answered_ids" not in out
    assert "## Research answers" not in (_run_dir(tmp_path) / "corpus-basis.md").read_text()


@pytest.mark.parametrize("sources", ["[b]", "[XPBD papers, web]", "[no/such/file.h]"])
def test_a_research_run_carries_topic_commissions_forward_whatever_their_sources(tmp_path, sources):
    _gap(tmp_path, sources)
    out = _run(tmp_path, [_provider()], research=True)
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["gap_ids"] == ["game-dev/G1"] and out["commissions"][0]["question"] == "q"
    assert (_run_dir(tmp_path) / "corpus-basis.md").is_file()


def test_a_research_run_with_a_low_id_and_no_commission_row_is_ok_and_synthesizes_nothing(tmp_path):
    basis = _basis(decisions=(("D1", "low"),))
    _put(tmp_path, "game-dev", found=_found(), basis=basis.replace("research_commissions: []", "research_commissions: [{id: G1, question: q}]"))
    out = _run(tmp_path, [_provider()], research=True)
    assert out["verdict"] == "ok" and [c["id"] for c in out["commissions"]] == ["game-dev/G1"]


def test_building_run_without_any_basis_halts_but_research_run_does_not(tmp_path):
    _put(tmp_path, "project-rag-ue-addon", found=_found(agent=ADDON))
    prov = [_provider("project-rag-ue-addon", ADDON)]
    out = _run(tmp_path, prov)
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MISSING
    ok = _run(tmp_path, prov, research=True)
    assert ok["verdict"] == "ok"
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_a_json_only_provider_with_a_stray_free_form_basis_is_ok_and_basis_owing_one_still_halts(tmp_path):
    only = {**_provider("project-rag-ue-addon", ADDON), "output_contract": "json-only"}
    _put(tmp_path, "project-rag-ue-addon", found=_found(agent=ADDON), basis="# gap report\nverdict: free-form\n")
    out = _run(tmp_path, [only])
    assert out["verdict"] == "ok" and out["cause"] is None
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()
    owing = {**only, "output_contract": "json-and-basis"}
    bad = _run(tmp_path, [owing])
    assert bad["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED
    assert "corpus-basis.md" in bad["message"]
    default = _run(tmp_path, [_provider("project-rag-ue-addon", ADDON)])
    assert default["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def test_a_json_only_provider_beside_a_basis_owing_one_leaves_the_basis_to_the_owing_one(tmp_path):
    only = {**_provider("project-rag-ue-addon", ADDON), "output_contract": "json-only"}
    _put(tmp_path, "project-rag-ue-addon", found=_found(agent=ADDON), basis="free form")
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider(), only])
    assert out["verdict"] == "ok" and out["decision_ids"] == ["game-dev/D1"]
    base = _run_dir(tmp_path)
    assert list(gate._check_basis((base / "corpus-basis.md").read_bytes())["sections"]) == ["game-dev/D1"]
    _put(tmp_path, "game-dev", found=_found())
    (base / "pre-planning/game-dev/corpus-basis.md").unlink()
    assert _run(tmp_path, [_provider(), only])["cause"] == ac.BELT_CAUSE_OUTPUT_MISSING


def test_two_providers_one_basis_merges_json_and_copies_basis(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _put(tmp_path, "project-rag-ue-addon", found=_found(agent=ADDON, findings=False, thin=True))
    out = _run(tmp_path, [_provider("project-rag-ue-addon", ADDON), _provider()])
    assert out["verdict"] == "ok"
    merged = json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())
    assert merged["producer"] == gate.MERGE_PRODUCER and merged["sizing"] == SIZING
    assert len(merged["findings"]) == 1 and len(merged["thin_corpus"]) == 1
    assert (_run_dir(tmp_path) / "pre-planning/game-dev/research-found-material.json").is_file()
    assert (_run_dir(tmp_path) / f"pre-planning/{UE_ADDON}/research-found-material.json").is_file()
    assert list(gate._check_basis((_run_dir(tmp_path) / "corpus-basis.md").read_bytes())["sections"]) == ["game-dev/D1"]


def test_two_bases_prefix_every_id_and_the_merge_validates(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(decisions=(("D1", "high"), ("D2", "med"))))
    _put(tmp_path, "other-plug", found=_found(agent="other-plug:belt"), basis=_basis(decisions=(("D1", "med"),), overall="med"))
    out = _run(tmp_path, [_provider(), _provider("other-plug", "other-plug:belt")])
    assert out["verdict"] == "ok"
    assert out["decision_ids"] == ["game-dev/D1", "game-dev/D2", "other-plug/D1"]
    text = (_run_dir(tmp_path) / "corpus-basis.md").read_bytes()
    parsed = gate._check_basis(text)
    assert list(parsed["sections"]) == ["game-dev/D1", "game-dev/D2", "other-plug/D1"]
    assert parsed["front"]["overall_confidence"] == "med"


def test_gap_ids_stay_unique_across_belts_when_each_numbers_its_own_from_g1(tmp_path):
    two = {"commissions": (("G1", "D2"),), "decisions": (("D1", "high"), ("D2", "low"))}
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(**two))
    _put(tmp_path, "other-plug", found=_found(agent="other-plug:belt"), basis=_basis(**two, overall="low"))
    out = _run(tmp_path, [_provider(), _provider("other-plug", "other-plug:belt")])
    assert out["verdict"] == "research_leg"
    assert out["gap_ids"] == ["game-dev/G1", "other-plug/G1"]
    assert len(set(out["gap_ids"])) == len(out["gap_ids"])
    assert [c["decision_id"] for c in out["commissions"]] == ["game-dev/D2", "other-plug/D2"]


def test_rerun_replaces_both_files(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _run(tmp_path, [_provider()])
    _put(tmp_path, "game-dev", found=_found(findings=False, thin=True), basis=_basis(decisions=(("D1", "med"),)))
    _run(tmp_path, [_provider()])
    assert json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())["findings"] == []
    assert "confidence: med" in (_run_dir(tmp_path) / "corpus-basis.md").read_text()


def test_a_halt_writes_no_run_level_file_even_when_one_provider_is_good(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _put(tmp_path, "other-plug", raw_found="")
    out = _run(tmp_path, [_provider(), _provider("other-plug", "other-plug:belt")])
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED and out["plugin"] == "other-plug"
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


@pytest.mark.parametrize("params", [
    {"run_id": "../x"}, {"run_id": "a/b"}, {"run_id": ""}, {"slot": "nope"}, {"providers": "x"},
    {"providers": [{"plugin": "../evil", "agent_type": "a:b"}]},
    {"providers": [{"plugin": "a/b", "agent_type": "a:b"}]},
    {"sizing": ""},
])
def test_unsafe_or_missing_params_are_refused(tmp_path, params):
    base = {"run_id": RUN, "slot": "pre-planning", "sizing": SIZING, "providers": [_provider()]}
    out = gate._handler({**base, **params}, repo_root=tmp_path)
    assert out["verdict"] == "refused" and out["ok"] is False
    assert not (tmp_path / "state").exists()


def _report(root, plugin, text):
    d = _run_dir(root) / "end-of-run"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{plugin}.md").write_text(text)


def test_repo_root_param_is_ignored_and_the_report_is_read_from_the_engine_root(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    out = _run(tmp_path, [_provider()], slot="end-of-run", repo_root=str(other))
    assert out["cause"] == "output_malformed" or out["cause"] is not None
    assert not (other / "state").exists()
    _report(tmp_path, "game-dev", "PASS\n")
    assert _run(tmp_path, [_provider()], slot="end-of-run", repo_root=str(other))["verdict"] == "ok"


def test_end_of_run_report_with_findings_is_ok_and_returns_them(tmp_path):
    _report(tmp_path, "game-dev", "1. used: PASS\n2. thin topic settled as fact: MISS - quote\nFINDING: gap\n")
    out = _run(tmp_path, [_provider()], slot="end-of-run")
    assert out["verdict"] == "ok" and out["cause"] is None
    assert [f["kind"] for f in out["findings"]] == ["MISS", "FINDING"]
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_end_of_run_verdicts_inside_headings_are_not_recorded(tmp_path):
    _report(tmp_path, "game-dev", "## 1. Corpus basis used: PASS\n### 2. Thin topic settled as fact: FINDING\n## MISS\n")
    out = _run(tmp_path, [_provider()], slot="end-of-run")
    assert out["verdict"] == "ok" and out["findings"] == []


def test_a_heading_verdict_after_several_colons_is_read_not_malformed(tmp_path):
    _report(tmp_path, "game-dev", "## Rubric 1: UE claims are sourced: FINDING\n## Rubric 2: matches findings: PASS\n")
    out = _run(tmp_path, [_provider()], slot="end-of-run")
    assert out["verdict"] == "ok", out


def test_an_unruled_report_names_its_first_line(tmp_path):
    _report(tmp_path, "game-dev", "\n# Alignment report\nprose\n")
    out = _run(tmp_path, [_provider()], slot="end-of-run")
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED and "first line: '# Alignment report'" in out["message"]


@pytest.mark.parametrize("text", [None, "", "  \n", "prose with no rubric word\n", "pass miss finding in lowercase\n", "the aligner does not PASS this run\n", "note: this would MISS nothing\n", "Note: MISS in the middle\n"])
def test_end_of_run_absent_empty_or_unruled_report_is_output_malformed(tmp_path, text):
    if text is not None:
        _report(tmp_path, "game-dev", text)
    out = _run(tmp_path, [_provider()], slot="end-of-run")
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED and out["plugin"] == "game-dev"


def test_end_of_run_missing_agent_halts(tmp_path):
    out = _run(tmp_path, [_provider(missing=True)], slot="end-of-run")
    assert out["cause"] == ac.BELT_CAUSE_AGENT_MISSING


def test_two_end_of_run_providers_each_owe_a_report(tmp_path):
    _report(tmp_path, "game-dev", "PASS\n")
    out = _run(tmp_path, [_provider(), _provider("other-plug", "other-plug:a")], slot="end-of-run")
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED and out["plugin"] == "other-plug"


def test_no_subprocess_starts_in_either_slot(tmp_path, monkeypatch):
    import subprocess

    def _boom(*a, **k):
        raise AssertionError("the gate must not spawn")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _boom)
    monkeypatch.setattr("os.system", _boom)
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _report(tmp_path, "game-dev", "PASS\n")
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"
    assert _run(tmp_path, [_provider()], slot="end-of-run")["verdict"] == "ok"
    assert _run(tmp_path, [_provider(missing=True)])["cause"] == ac.BELT_CAUSE_AGENT_MISSING


def test_registered_and_classified_as_a_writing_op():
    assert OP_MODULE_MAP[gate.OP_NAME] == "coordinator_core.ops.dispatch_emit.research_belt_gate_op"
    assert OP_CLASSIFICATION[gate.OP_NAME] is OpClass.MUTATING


def _ue(monkeypatch, value=True, *, providers=None):
    from coordinator_core.ops.dispatch_emit import ue_mandatory_belt

    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _r: value)
    rows = [_provider()] if providers is None else providers
    monkeypatch.setattr(gate._belts, "resolve", lambda *_a, **_k: {"providers": rows})


def _end_report(root: Path, text: str, plugin="game-dev") -> None:
    d = root / "state" / "warp" / RUN / "end-of-run"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{plugin}.md").write_text(text)


def _end(root: Path, tshirt="M"):
    return gate._handler(
        {"run_id": RUN, "slot": "end-of-run", "providers": [_provider()], "sizing": SIZING, "tshirt": tshirt}, repo_root=root)


@pytest.mark.parametrize("slot", ["pre-planning", "end-of-run"])
def test_empty_slots_use_the_sizing_when_the_caller_omits_tshirt(tmp_path, monkeypatch, slot):
    (tmp_path / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n")
    monkeypatch.setattr(gate._belts, "installed_plugin_roots", lambda: [])
    sizing = tmp_path / SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text("estimate: {tshirt: S}\n")

    assert _run(tmp_path, [], slot=slot)["verdict"] == "ok"
    out = _run(tmp_path, [], slot=slot, tshirt="M")
    assert (out["verdict"], out["cause"], out["slot"]) == (
        ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_DECLARATION_MISSING, slot,
    )
    (tmp_path / "coordinator.local.md").unlink()
    assert _run(tmp_path, [], slot=slot, tshirt="M")["verdict"] == "ok"


@pytest.mark.parametrize("report, cause", [
    (None, ac.BELT_CAUSE_OUTPUT_MISSING),
    ("plain prose\n", ac.BELT_CAUSE_OUTPUT_MALFORMED),
])
def test_mandatory_aligner_output_is_validated(tmp_path, monkeypatch, report, cause):
    _ue(monkeypatch)
    if report is not None:
        _end_report(tmp_path, report)

    out = _end(tmp_path)
    assert (out["verdict"], out["cause"]) == (ac.HALT_RESEARCH_BELT, cause)
    assert _run(tmp_path, [], slot="end-of-run", tshirt="S")["verdict"] == "ok"
    _ue(monkeypatch, False)
    assert _run(tmp_path, [], slot="end-of-run", tshirt="M")["verdict"] == "ok"


def test_mandatory_aligner_with_an_unreadable_report_halts_agent_failed(tmp_path, monkeypatch):
    _ue(monkeypatch)
    report = _run_dir(tmp_path) / "end-of-run" / "game-dev.md"
    report.mkdir(parents=True)

    out = _end(tmp_path)
    assert (out["verdict"], out["cause"]) == (
        ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_AGENT_FAILED,
    )


def test_a_submitted_report_cannot_replace_an_owed_aligner(tmp_path, monkeypatch):
    other = _provider("other", "other:aligner")
    _ue(monkeypatch, providers=[other, _provider()])
    _end_report(tmp_path, "- PASS: other\n", plugin="other")
    out = _run(tmp_path, [other], slot="end-of-run", tshirt="M")
    assert (out["verdict"], out["cause"], out["plugin"]) == (
        ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_OUTPUT_MISSING, "game-dev",
    )
    _end_report(tmp_path, "- PASS: required\n")
    assert _run(tmp_path, [other], slot="end-of-run", tshirt="M")["verdict"] == "ok"


def test_submitted_provider_cannot_supply_a_missing_declaration(tmp_path, monkeypatch):
    _ue(monkeypatch, providers=[])
    _end_report(tmp_path, "- PASS: submitted\n")
    out = _end(tmp_path)
    assert out["cause"] == ac.BELT_CAUSE_DECLARATION_MISSING


def test_a_submitted_provider_cannot_waive_the_declared_basis(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _put(tmp_path, "game-dev", found=_found())
    submitted = {**_provider(), "output_contract": "json-only"}
    assert _run(tmp_path, [submitted], tshirt="M")["cause"] == ac.BELT_CAUSE_OUTPUT_MISSING
    _put(tmp_path, "game-dev", basis=_basis())
    assert _run(tmp_path, [submitted], tshirt="M")["verdict"] == "ok"


@pytest.mark.parametrize("kind,line", [("FINDING", "unsourced UE claim: b drifted"), ("MISS", "b drifted")])
def test_a_ue_repo_at_m_never_halts_on_an_end_of_run_unsourced_finding_or_miss(tmp_path, monkeypatch, kind, line):
    _ue(monkeypatch)
    _end_report(tmp_path, f"- PASS: a\n- {kind}: {line}\n")
    out = _end(tmp_path)
    assert out["verdict"] == "ok" and out.get("cause") is None
    assert out["findings"] and out["findings"][0]["kind"] == kind and out["findings"][0]["halting"]


def test_a_malformed_end_of_run_report_still_halts_output_malformed(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _end_report(tmp_path, "no rubric line here\n")
    out = _end(tmp_path)
    assert out["verdict"] == "research_belt" and out["cause"] == "output_malformed"


@pytest.mark.parametrize("line", [
    "- FINDING: minor, unsourced UE claim",
    "- FINDING: unsourced UE claim, disclosed in the synthesis",
    "- FINDING (disclosed, not a finding): x",
    "- FINDING: b drifted",
    "## 1. UE claims are sourced: FINDING",
    "### 2. Gaps: MISS",
    "  ## 3. Gaps: MISS",
])
def test_a_ue_repo_at_m_does_not_halt_on_minor_disclosed_plain_or_header_lines(tmp_path, monkeypatch, line):
    _ue(monkeypatch)
    _end_report(tmp_path, f"- PASS: a\n{line}\n")
    out = _end(tmp_path)
    assert out["verdict"] == "ok" and not any(f["halting"] for f in out["findings"])
    assert not any(f["text"].lstrip().startswith("#") for f in out["findings"])


def test_findings_ride_the_ok_reply_with_only_real_lines(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _end_report(tmp_path, "## 1. x: FINDING\n- FINDING: minor\n- FINDING: plain\n- MISS: quote\n")
    out = _end(tmp_path)
    assert out["verdict"] == "ok" and len(out["findings"]) == 3
    assert sum(f["halting"] for f in out["findings"]) == 1


def test_an_end_of_run_finding_is_reported_not_halted_below_m_or_outside_a_ue_repo(tmp_path, monkeypatch):
    _end_report(tmp_path, "- FINDING: b drifted\n")
    _ue(monkeypatch, False)
    assert _end(tmp_path)["verdict"] == "ok"
    _ue(monkeypatch, True)
    out = _end(tmp_path, tshirt="S")
    assert out["verdict"] == "ok" and out["findings"]


def test_a_ue_repo_at_m_halts_on_an_invalid_pre_planning_output(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _put(tmp_path, "game-dev", raw_found="{not json")
    out = gate._handler(
        {"run_id": RUN, "slot": "pre-planning", "providers": [_provider()], "sizing": SIZING, "tshirt": "M"}, repo_root=tmp_path)
    assert out["verdict"] == "research_belt" and out["cause"] == "output_malformed"


def test_a_non_ue_diff_in_a_ue_repo_owes_no_end_of_run_provider_but_a_ue_one_does(tmp_path, monkeypatch):
    _ue(monkeypatch, providers=[])
    out = gate._handler({"run_id": RUN, "slot": "end-of-run", "providers": [], "sizing": SIZING, "tshirt": "M",
                         "writes": ["scripts/a.py"]}, repo_root=tmp_path)
    assert out["verdict"] == "ok"
    out = gate._handler({"run_id": RUN, "slot": "end-of-run", "providers": [], "sizing": SIZING, "tshirt": "M",
                         "writes": ["Source/Foo.cpp"]}, repo_root=tmp_path)
    assert out["cause"] == "declaration_missing"
    out = gate._handler({"run_id": RUN, "slot": "end-of-run", "providers": [], "sizing": SIZING, "tshirt": "M"},
                        repo_root=tmp_path)
    assert out["cause"] == "declaration_missing"


def test_a_research_call_ignores_scratch_writes_and_owes_the_repo_wide_slot(tmp_path, monkeypatch):
    _ue(monkeypatch, providers=[])
    base = {"run_id": RUN, "slot": "end-of-run", "providers": [], "sizing": SIZING, "tshirt": "M", "writes": ["scripts/a.py"]}
    assert gate._handler({**base, "research": False}, repo_root=tmp_path)["verdict"] == "ok"
    assert gate._handler({**base, "research": True}, repo_root=tmp_path)["cause"] == "declaration_missing"


def test_an_owed_slot_is_resolved_repo_wide_whatever_the_call_writes(tmp_path, monkeypatch):
    _ue(monkeypatch, providers=[])
    seen = []

    def fake(slot, root, writes=(), **_k):
        seen.append((slot, list(writes)))
        return {"providers": []}

    monkeypatch.setattr(gate._belts, "resolve", fake)
    base = {"run_id": RUN, "slot": "pre-planning", "providers": [], "sizing": SIZING, "tshirt": "M", "writes": ["docs/a.md"]}
    out = gate._handler(base, repo_root=tmp_path)
    assert out["cause"] == "declaration_missing" and "size-gated" not in str(out)
    assert seen == [("pre-planning", [])]
    seen.clear()
    assert gate._handler({**base, "tshirt": "S"}, repo_root=tmp_path)["verdict"] == "ok"
    assert seen == []


def test_a_header_line_miss_is_counted_not_silently_dropped(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _end_report(tmp_path, "## 1. Gaps: MISS\n- PASS: a\n")
    out = _end(tmp_path)
    assert out["verdict"] == "ok" and out["findings"] == [] and out["headers_skipped"] == 1


def test_a_commission_source_with_parent_traversal_is_not_reachable_but_absolute_is(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("x")
    bases = gate._Bases()
    assert gate._reachable_text("docs/a.md", tmp_path, bases)
    assert gate._reachable_text(str(tmp_path / "docs/a.md"), tmp_path, bases)
    assert not gate._reachable_text("docs/../docs/a.md", tmp_path, bases)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.md").write_text("x")
    assert not gate._reachable_text(str(outside / "b.md"), tmp_path / "docs", bases)
    assert gate._reachable_text(str(outside / "b.md"), tmp_path / "docs", gate._Bases(engine_roots=(outside,)))
    assert not gate._reachable_text(str(tmp_path / "docs/../docs/a.md"), tmp_path, bases)


def test_search_bases_reads_engine_roots_and_band_names_from_the_settings_home(tmp_path, monkeypatch):
    (tmp_path / "machine-local").mkdir()
    (tmp_path / "machine-local/unreal.local.toml").write_text(
        '[unreal]\ninstall_root = "/ue/a"\n[unreal.engines.x]\nengine_root = "/ue/b"\n')
    bands = tmp_path / "project-rag" / "band-file-literal"
    bands.mkdir(parents=True)
    (bands / ("ue-source-" + "0123456789abcdef" + ".literal.sqlite")).write_text("")
    (bands / "junk.txt").write_text("")
    monkeypatch.setattr(gate, "settings_home", lambda: tmp_path)
    bases = _REAL_SEARCH_BASES()
    assert bases.engine_roots == (Path("/ue/a"), Path("/ue/b"))
    assert bases.bands == frozenset({"ue-source"})


def _skip_ok(out, plugin="game-dev"):
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [(plugin, "rag_degraded")]
    assert [r["owner"] for r in out["thin"] if r["topic"] == "project-rag index"] == [plugin]
    assert ac.BELT_SKIP_RAG_DEGRADED not in ac.BELT_CAUSES


def test_a_rag_degraded_found_file_with_no_basis_is_a_typed_skip_with_a_thin_row(tmp_path):
    _put(tmp_path, "game-dev", found={**_found(findings=False), "rag_degraded": "census_in_progress_retry (0/0 files indexed)"})
    out = _run(tmp_path, [_provider()])
    _skip_ok(out)
    assert "census_in_progress_retry" in out["thin"][0]["note"]
    merged = json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())
    assert merged["thin_corpus"] and "rag_degraded" not in merged
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_empty_rows_with_a_failing_basis_are_the_same_skip(tmp_path):
    _put(tmp_path, "game-dev", found=_found(findings=False),
         basis=_basis(decisions=(("D1", "low"),), blocks={"D1": _block("low", gaps='""')}))
    _skip_ok(_run(tmp_path, [_provider()]))


def test_a_degraded_provider_beside_a_good_one_leaves_the_good_basis_published(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _put(tmp_path, "rag", found={**_found(agent=ADDON, findings=False), "rag_degraded": "down"})
    out = _run(tmp_path, [_provider(), _provider("rag", ADDON)])
    _skip_ok(out, "rag")
    assert out["decision_ids"] == ["game-dev/D1"]


def test_a_non_degraded_provider_with_a_failing_basis_still_halts_malformed(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(verdict="INSUFFICIENT"))
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def test_a_non_json_found_file_still_halts_malformed_even_for_a_degraded_run(tmp_path):
    _put(tmp_path, "game-dev", raw_found="not json")
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def _json_only(plugin="rag", agent=ADDON):
    return {**_provider(plugin, agent), "output_contract": "json-only"}


def test_a_json_only_provider_declaring_rag_degraded_is_the_same_skip_with_a_thin_row(tmp_path):
    _put(tmp_path, "rag", found={**_found(agent=ADDON, findings=False), "rag_degraded": "census_in_progress_retry"})
    out = _run(tmp_path, [_json_only()])
    _skip_ok(out, "rag")
    assert "census_in_progress_retry" in out["thin"][0]["note"]
    merged = json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())
    assert merged["thin_corpus"] and "rag_degraded" not in merged


def test_a_json_only_provider_with_empty_lists_and_no_rag_degraded_key_records_no_skip(tmp_path):
    _put(tmp_path, "rag", found=_found(agent=ADDON, findings=False))
    out = _run(tmp_path, [_json_only()])
    assert out["verdict"] == "ok" and out["skipped"] == []
    assert not [r for r in out["thin"] if r["topic"] == "project-rag index"]


@pytest.mark.parametrize("bad", ["", 3])
def test_a_blank_or_non_string_rag_degraded_is_malformed(tmp_path, bad):
    _put(tmp_path, "game-dev", found={**_found(), "rag_degraded": bad}, basis=_basis())
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


_SHA40 = "a" * 40


def _git_head(root: Path, sha: str = _SHA40) -> None:
    (root / ".git" / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / ".git" / "refs" / "heads" / "main").write_text(sha + "\n")


def _row(cite, **extra):
    return {"topic": "t", "tool": "x", "query": "q", "cite": cite, "summary": "s", **extra}


def _published_findings(root: Path) -> list[dict]:
    return json.loads((_run_dir(root) / "research-found-material.json").read_text())["findings"]


def test_an_unpinned_repo_cite_is_pinned_to_head_and_a_non_bearing_row_is_dropped(tmp_path):
    _git_head(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x\n")
    found = _found(findings=False)
    found["findings"] = [
        _row("pkg/a.py:3"), _row("pkg/a.py", bearing=True), _row("pkg/gone.md", bearing=False),
        _row("https://example.com/x"), _row("pkg/a.py:9@" + "b" * 12),
    ]
    _put(tmp_path, "game-dev", found=found, basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok"
    cites = [r["cite"] for r in _published_findings(tmp_path)]
    assert cites == [f"pkg/a.py:3@{_SHA40}", f"pkg/a.py@{_SHA40}", "https://example.com/x", "pkg/a.py:9@" + "b" * 12]
    assert all("bearing" not in r for r in _published_findings(tmp_path))
    assert [r["cite"] for r in out["findings"]] == cites


def test_dropping_every_non_bearing_row_is_not_a_degraded_provider(tmp_path):
    _git_head(tmp_path)
    found = _found(findings=False)
    found["findings"] = [_row("c", bearing=False)]
    _put(tmp_path, "game-dev", found=found, basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["skipped"] == [] and _published_findings(tmp_path) == []


def test_a_cite_stays_unpinned_when_head_is_unresolvable_or_the_path_escapes_the_root(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x\n")
    found = _found(findings=False)
    found["findings"] = [_row("pkg/a.py")]
    _put(tmp_path, "game-dev", found=found, basis=_basis())
    _run(tmp_path, [_provider()])
    assert _published_findings(tmp_path)[0]["cite"] == "pkg/a.py"
    _git_head(tmp_path)
    found["findings"] = [_row("../outside.py"), _row(str(tmp_path.parent / "outside.py"))]
    _put(tmp_path, "game-dev", found=found, basis=_basis())
    _run(tmp_path, [_provider()])
    assert [r["cite"] for r in _published_findings(tmp_path)] == ["../outside.py", str(tmp_path.parent / "outside.py")]


def test_head_is_read_from_packed_refs_and_a_non_boolean_bearing_is_malformed(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git" / "packed-refs").write_text(f"# pack\n{'c' * 40} refs/heads/main\n")
    assert gate._head_sha(tmp_path) == "c" * 40
    found = _found(findings=False)
    found["findings"] = [_row("c", bearing="no")]
    _put(tmp_path, "game-dev", found=found, basis=_basis())
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


_BELT_SELF_LINES = [
    "- FINDING: unsourced, cite lacks a sha pin",
    "- FINDING: the UGroomAsset cite does not bear on the change; drop the row",
    "- MISS: engine_domain_status probe was not run",
    "- MISS: reference-library `status` was refused",
    "- FINDING: mcp__reference-library__status gave no queryable corpus",
    "- FINDING: belt-self: unsourced undisclosed row",
]


def _end_writes(root: Path, writes, tshirt="M"):
    return gate._handler(
        {"run_id": RUN, "slot": "end-of-run", "providers": [_provider()], "sizing": SIZING, "tshirt": tshirt,
         "writes": writes}, repo_root=root)


@pytest.mark.parametrize("line", _BELT_SELF_LINES)
@pytest.mark.parametrize("writes", [["Source/Foo.cpp"], []])
def test_a_belt_self_line_is_classed_and_never_halting_on_any_diff(tmp_path, monkeypatch, line, writes):
    _ue(monkeypatch)
    _end_report(tmp_path, f"- PASS: a\n{line}\n")
    out = _end_writes(tmp_path, writes)
    assert out["verdict"] == "ok" and [f["class"] for f in out["findings"]] == ["belt_self"]
    assert not out["findings"][0]["halting"]


def test_a_diff_line_that_mentions_a_pin_and_a_sha_is_diff_class_and_halts_on_a_ue_diff(tmp_path, monkeypatch):
    _ue(monkeypatch)
    _end_report(tmp_path, "- FINDING: unsourced claim about pin handling, see sha in a.py\n")
    out = _end_writes(tmp_path, ["Source/Foo.cpp"])
    assert [(f["class"], f["halting"]) for f in out["findings"]] == [("diff", True)]


@pytest.mark.parametrize("writes,halting", [(["scripts/a.py"], False), (["Source/Foo.cpp"], True), ([], True)])
def test_a_diff_class_miss_and_unsourced_finding_halt_only_when_the_diff_may_touch_ue(tmp_path, monkeypatch, writes, halting):
    _ue(monkeypatch)
    _end_report(tmp_path, "- MISS: b drifted\n- FINDING: unsourced UE claim in a.py\n")
    out = _end_writes(tmp_path, writes)
    assert out["verdict"] == "ok" and [f["class"] for f in out["findings"]] == ["diff", "diff"]
    assert [f["halting"] for f in out["findings"]] == [halting, halting]


def test_a_no_ue_path_diff_with_a_miss_and_an_unsourced_finding_replies_ok_with_no_halting_row(tmp_path):
    _end_report(tmp_path, "- PASS: a\n- MISS: x\n- FINDING: unsourced claim\n")
    out = _end_writes(tmp_path, ["a.py", "docs/b.md"], tshirt=None)
    assert out["verdict"] == "ok" and len(out["findings"]) == 2 and not any(f["halting"] for f in out["findings"])


def _expected(root):
    return _run_dir(root) / "pre-planning" / "game-dev" / "research-found-material.json"


def _found_missing(out):
    return out["verdict"] == "ok" and [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", "found_missing")]


def _miss_message(out):
    return out["skipped"][0]["message"]


def test_found_missing_names_the_expected_absolute_path_and_a_dir_that_was_never_created(tmp_path):
    out = _run(tmp_path, [_provider()])
    assert _found_missing(out)
    assert _expected(tmp_path).as_posix() in _miss_message(out)
    assert "does not exist" in _miss_message(out)


def test_found_missing_names_a_found_file_written_elsewhere_under_the_run_dir(tmp_path):
    stray = _run_dir(tmp_path) / "pre-planning" / "other-plugin" / "research-found-material.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}")
    out = _run(tmp_path, [_provider()])
    assert _found_missing(out)
    assert "written elsewhere" in _miss_message(out) and stray.as_posix() in _miss_message(out)


def test_the_stray_found_scan_counts_nonmatching_entries_toward_its_cap(tmp_path, monkeypatch):
    run_dir = _run_dir(tmp_path)
    pre = run_dir / "pre-planning"
    (pre / "empty").mkdir(parents=True)
    (pre / "other").mkdir()
    (pre / "other" / gate.FOUND_FILE).write_text("{}")
    # Give the scan a fixed order so the first entry is guaranteed not to match.
    with os.scandir(pre) as entries:
        ordered = sorted(entries, key=lambda entry: entry.name)
    monkeypatch.setattr(gate, "scandir", lambda _path: nullcontext(iter(ordered)))
    expected = _expected(tmp_path)
    assert len(gate._stray_found(run_dir, expected)) == 1
    monkeypatch.setattr(gate, "_STRAY_SCAN_CAP", 1)
    assert gate._stray_found(run_dir, expected) == []


def test_found_missing_ignores_the_agents_claimed_repo_root(tmp_path):
    agent_root = tmp_path / "agent-root"
    stray = agent_root / "state" / "warp" / RUN / "pre-planning" / "game-dev" / "research-found-material.json"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}")
    root = tmp_path / "gate-root"
    root.mkdir()
    out = _run(root, [_provider()], repo_root=str(agent_root))
    assert _found_missing(out)
    assert _expected(root).as_posix() in _miss_message(out)
    assert agent_root.as_posix() not in _miss_message(out)
    assert not (_expected(root)).exists()


def test_found_missing_ignores_a_symlinked_alternate_provider_dir(tmp_path):
    pre = _run_dir(tmp_path) / "pre-planning"
    pre.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / gate.FOUND_FILE).write_text("{}")
    try:
        (pre / "other").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    out = _run(tmp_path, [_provider()])
    assert _found_missing(out)
    assert "written elsewhere" not in _miss_message(out)


def test_found_missing_with_an_existing_dir_names_what_it_holds_or_that_it_is_empty(tmp_path):
    _put(tmp_path, "game-dev")
    assert "exists and is empty" in _miss_message(_run(tmp_path, [_provider()]))
    _put(tmp_path, "game-dev", basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert "holds no research-found-material.json" in _miss_message(out) and "corpus-basis.md" in _miss_message(out)
    assert _expected(tmp_path).as_posix() in _miss_message(out)


def test_a_present_found_file_still_passes_the_gate_with_no_diagnostic(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None


_PROOF = {"source": "unreal", "bands": ["engine-source"], "queries": 3}
_ADDON_PLUGIN = "project-rag-ue-addon"


def _ue_repo(monkeypatch, ue=True):
    from coordinator_core.ops.dispatch_emit import ue_research_route as route

    monkeypatch.setattr(route, "is_ue_repo", lambda _root: ue)


def _addon_run(root, found, basis=None, **over):
    _put(root, _ADDON_PLUGIN, found=found, basis=basis or _basis())
    return _run(root, [_provider(_ADDON_PLUGIN, ADDON)], **over)


def test_a_found_doc_without_the_band_proof_key_still_passes_in_a_non_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch, ue=False)
    out = _addon_run(tmp_path, _found(ADDON, thin=True))
    assert out["verdict"] == "ok" and out["cause"] is None


def test_a_non_addon_provider_without_the_key_still_passes_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    _put(tmp_path, "game-dev", found=_found(thin=True), basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None


def test_the_addon_thin_rows_without_proof_halt_ue_bands_unsearched_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, _found(ADDON, thin=True))
    assert (out["verdict"], out["cause"], out["plugin"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_UE_BANDS_UNSEARCHED, _ADDON_PLUGIN)
    assert "ue_bands_searched" in out["message"]
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_the_addon_thin_rows_with_valid_proof_keep_the_prior_verdict(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, {**_found(ADDON, thin=True), "ue_bands_searched": _PROOF})
    assert out["verdict"] == "ok" and out["cause"] is None and len(out["thin"]) == 1


@pytest.mark.parametrize("proof", [
    {**_PROOF, "source": "web"}, {**_PROOF, "bands": []}, {**_PROOF, "queries": 0}, {"source": "unreal"},
])
def test_an_addon_proof_that_does_not_prove_a_search_halts_ue_bands_unsearched(tmp_path, monkeypatch, proof):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, {**_found(ADDON, thin=True), "ue_bands_searched": proof})
    assert out["cause"] == ac.BELT_CAUSE_UE_BANDS_UNSEARCHED


@pytest.mark.parametrize("proof", ["x", [], {"bands": "a"}, {"queries": True}, {"source": 1}])
def test_a_malformed_band_proof_block_is_output_malformed(tmp_path, monkeypatch, proof):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, {**_found(ADDON), "ue_bands_searched": proof})
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def test_the_addon_with_findings_only_and_no_proof_is_not_refused(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, _found(ADDON))
    assert out["verdict"] == "ok"


def test_a_knowledge_gap_halt_without_band_proof_is_ue_bands_unsearched_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    out = _addon_run(tmp_path, _found(ADDON), basis=gap, answers=True)
    assert (out["verdict"], out["cause"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_UE_BANDS_UNSEARCHED)


def test_an_empty_addon_found_doc_halts_output_missing_naming_the_belt_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    out = _addon_run(tmp_path, _found(ADDON, findings=False), basis=gap, answers=True)
    assert (out["verdict"], out["cause"], out["plugin"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_OUTPUT_MISSING, _ADDON_PLUGIN)
    assert _ADDON_PLUGIN in out["message"] and "returned no research material" in out["message"]


def test_an_empty_findings_addon_doc_with_valid_band_proof_is_not_output_missing(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    out = _addon_run(tmp_path, {**_found(ADDON, findings=False), "ue_bands_searched": _PROOF}, basis=gap, answers=True)
    assert out["cause"] != ac.BELT_CAUSE_OUTPUT_MISSING


def test_an_empty_findings_addon_doc_with_only_thin_rows_is_not_output_missing(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    out = _addon_run(tmp_path, _found(ADDON, findings=False, thin=True))
    assert out["cause"] == ac.BELT_CAUSE_UE_BANDS_UNSEARCHED


def test_an_unanswered_commission_with_band_proof_is_flagged_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    out = _addon_run(tmp_path, {**_found(ADDON), "ue_bands_searched": _PROOF}, basis=gap, answers=True)
    _flagged(out, f"{_ADDON_PLUGIN}/G1")


def test_a_url_only_commission_source_does_not_pass_the_gate_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    _gap(tmp_path, "[https://e.com/doc]")
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["carried"] == []


def test_a_reachable_path_commission_source_still_passes_in_a_ue_repo(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x")
    _gap(tmp_path, "[docs/a.md]")
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"


def _local_gap(root, question="Where in the repo is X defined?", sources="[b]", plugin="game-dev", found=None):
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    gap = gap.replace("suggested_sources: [b]", f"suggested_sources: {sources}").replace("question: q,", f"question: '{question}',")
    _put(root, plugin, found=found if found is not None else _found(), basis=gap)


def test_a_repo_local_open_commission_on_a_healthy_corpus_folds_to_a_thin_row_at_answers_true(tmp_path):
    _local_gap(tmp_path)
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert any(r["topic"] == "game-dev/G1" and "commission_repo_local" in r["note"] for r in out["thin"])
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", ac.BELT_SKIP_COMMISSION_REPO_LOCAL)]
    assert out["commissions"] == [] and out["gap_ids"] == []
    merged = (_run_dir(tmp_path) / "research-found-material.json").read_bytes()
    assert any(r["topic"] == "game-dev/G1" for r in json.loads(merged)["thin_corpus"])


def test_a_this_repo_phrase_commission_folds_to_a_repo_local_thin_row_at_answers_true(tmp_path):
    _local_gap(tmp_path, question="What does this repo do about skins?")
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", ac.BELT_SKIP_COMMISSION_REPO_LOCAL)]


def test_a_non_repo_question_without_a_local_name_is_flagged_at_answers_true(tmp_path):
    _local_gap(tmp_path, question="What does the vendor recommend about skins?")
    out = _run(tmp_path, [_provider()], answers=True)
    _flagged(out, "game-dev/G1")


def test_a_repo_local_commission_still_gets_the_research_leg_at_answers_false(tmp_path):
    _local_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and [c["id"] for c in out["commissions"]] == ["game-dev/G1"]


def test_a_path_naming_commission_that_exists_under_the_repo_is_local(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x")
    _local_gap(tmp_path, question="What does docs/a.md define?")
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"


@pytest.mark.parametrize("question,sources", [
    ("Where in the repo is X, see https://e.com/doc ?", "[b]"),
    ("how should we shape the thing", "[b]"),
    ("How should this repo handle retries in the repo?", "[b]"),
    ("how should compose_fused_head symbol be shaped", "[b]"),
    ("What does docs/missing.md define?", "[b]"),
])
def test_a_commission_that_is_not_repo_local_is_flagged_unanswered(tmp_path, question, sources):
    _local_gap(tmp_path, question=question, sources=sources)
    _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")


@pytest.mark.parametrize("question", ["compose_fused_head symbol", "Where is dense_wiring.json read?", "What does gate.py define?"])
def test_a_symbol_or_bare_filename_commission_is_repo_local(tmp_path, question):
    assert gate._repo_local({"question": question, "suggested_sources": ["b"]}, tmp_path) is True


def test_a_url_suggested_source_is_never_repo_local(tmp_path):
    row = {"question": "Where in the repo is X defined?", "suggested_sources": ["https://e.com/doc"]}
    assert gate._repo_local(row, tmp_path) is False
    assert gate._repo_local({**row, "suggested_sources": ["b"]}, tmp_path) is True


def test_a_mixed_local_and_external_set_halts_naming_only_the_external_id(tmp_path):
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"), ("G2", "D2")))
    gap = "\n".join(
        ln.replace("question: q,", "question: 'Where in the repo is X?',") if "{id: G1," in ln else ln
        for ln in gap.splitlines()) + "\n"
    _put(tmp_path, "game-dev", found=_found(), basis=gap)
    out = _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G2")
    assert "game-dev/G1" not in out["flag"]


def test_a_repo_local_commission_with_a_valid_answer_is_published_not_folded(tmp_path):
    _local_gap(tmp_path)
    _answer(tmp_path, "game-dev/G1", cites=["corpus/a.md"])
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "ok" and out["answered_ids"] == ["game-dev/G1"]
    assert out["skipped"] == [] and out["thin"] == []


def test_a_ue_addon_run_whose_only_missing_commissions_are_repo_local_is_ok_not_ue_bands_unsearched(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    gap = gap.replace("question: q,", "question: 'Where in the repo is X defined?',")
    out = _addon_run(tmp_path, _found(ADDON), basis=gap, answers=True)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert [s["cause"] for s in out["skipped"]] == [ac.BELT_SKIP_COMMISSION_REPO_LOCAL]


DSIZING = "state/sizings/2026-11/2026-11-30-s.yaml"
PRIOR = "warp-2026-11-30-s-20261129T000000-bbbbbb"


def _prior_put(root: Path, plugin: str, *, found, basis=None):
    d = root / "state" / "warp" / PRIOR / "pre-planning" / plugin
    d.mkdir(parents=True, exist_ok=True)
    (d / "research-found-material.json").write_text(json.dumps(found))
    if basis is not None:
        (d / "corpus-basis.md").write_text(basis)


def _link(root: Path, **fields):
    _run_dir(root).mkdir(parents=True, exist_ok=True)
    (_run_dir(root) / "run.json").write_text(json.dumps(fields))


@pytest.mark.parametrize("field,value", [("resumed_from", PRIOR), ("adopted_from", [PRIOR]), ("supersedes", PRIOR)])
def test_a_resumed_run_with_no_found_file_of_its_own_carries_the_lineage_run_file(tmp_path, field, value):
    _prior_put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _link(tmp_path, **{field: value})
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None
    base = _run_dir(tmp_path)
    assert (base / "pre-planning/game-dev/research-found-material.json").is_file()
    assert (base / "research-found-material.json").is_file() and (base / "corpus-basis.md").is_file()


def test_a_run_with_no_lineage_found_file_now_degrade_to_found_missing(tmp_path):
    _prior_put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _link(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert _found_missing(out)


def test_a_lineage_run_without_the_providers_file_now_degrade_to_found_missing(tmp_path):
    _prior_put(tmp_path, "other-plugin", found=_found())
    _link(tmp_path, resumed_from=PRIOR)
    out = _run(tmp_path, [_provider()])
    assert _found_missing(out)


def test_the_runs_own_found_file_wins_over_the_lineage_one(tmp_path):
    _prior_put(tmp_path, "game-dev", found=_found(findings=False, thin=True), basis=_basis())
    _put(tmp_path, "game-dev", found=_found(), basis=_basis())
    _link(tmp_path, resumed_from=PRIOR)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["thin"] == []


def _sizing_link(root: Path, run: str, sizing=DSIZING):
    """Bind `run` to `sizing` in its run.json and the bound-run index, as `requirements_ledger._write_run` does."""
    from coordinator_core.ops.dispatch_emit import halted_run

    d = root / "state" / "warp" / run
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": sizing}))
    halted_run.track_run_binding(d, sizing)


def _put_run(root: Path, run: str, found):
    d = root / "state" / "warp" / run / "pre-planning" / "game-dev"
    d.mkdir(parents=True, exist_ok=True)
    (d / "research-found-material.json").write_text(json.dumps(found))


def test_carry_only_reuses_the_newest_same_sizing_run_found_material(tmp_path):
    older, newer = "warp-2026-11-30-s-20261101T000000-cccccc", "warp-2026-11-30-s-20261102T000000-dddddd"
    _sizing_link(tmp_path, RUN)
    _sizing_link(tmp_path, older)
    _sizing_link(tmp_path, newer)
    _put_run(tmp_path, older, _found(findings=False, thin=True))
    _put_run(tmp_path, newer, _found())
    out = _run(tmp_path, [_provider()], carry_only=True)
    assert out["verdict"] == "carried" and out["found_path"] == f"state/warp/{RUN}/research-found-material.json"
    assert json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())["thin_corpus"] == []


def test_carry_only_with_no_prior_found_material_replies_a_typed_gap(tmp_path):
    _sizing_link(tmp_path, RUN)
    other = "warp-2026-11-30-other-20261101T000000-cccccc"
    _sizing_link(tmp_path, other, sizing="state/sizings/2026-11/2026-11-30-other.yaml")
    _put_run(tmp_path, other, _found())
    out = _run(tmp_path, [_provider()], carry_only=True)
    assert out["verdict"] == "gap" and out["cause"] == "no_prior_found_material"
    assert not (_run_dir(tmp_path) / "research-found-material.json").exists()


def test_carry_only_never_halts_the_run(tmp_path):
    _sizing_link(tmp_path, RUN)
    out = _run(tmp_path, [_provider()], carry_only=True)
    assert out["verdict"] == "gap" and out["verdict"] != ac.HALT_RESEARCH_BELT


def test_without_carry_only_a_same_sizing_run_file_still_feeds_the_full_gate(tmp_path):
    _sizing_link(tmp_path, RUN)
    _sizing_link(tmp_path, PRIOR)
    _put_run(tmp_path, PRIOR, _found())
    (tmp_path / "state" / "warp" / PRIOR / "pre-planning" / "game-dev" / "corpus-basis.md").write_text(_basis())
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"




def _lane(monkeypatch, down):
    from coordinator_core.ops.dispatch_emit import stage_rag_gate_op

    calls = []
    monkeypatch.setattr(stage_rag_gate_op, "_semantic_lane_down", lambda root: calls.append(root) or down)
    return calls


def test_a_revise_note_naming_the_commission_id_with_a_cite_answers_it(tmp_path):
    _context(tmp_path, notes="game-dev/G1: answered, see docs/notes/answer.md for the shape")
    _prose_gap(tmp_path)
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["via"] == "revise_notes" and row["sources"] == ["docs/notes/answer.md"]


def test_a_revise_note_naming_only_a_longer_id_does_not_answer_the_commission(tmp_path):
    _context(tmp_path, notes="- G10 and xG1 and G1-b are settled: https://e.com/spec")
    _prose_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and not out.get("carried")


def test_a_revise_note_naming_the_bare_id_with_a_url_cite_answers_it(tmp_path):
    _context(tmp_path, notes="- G1 is settled: https://e.com/spec")
    _prose_gap(tmp_path)
    assert _carried_ok(_run(tmp_path, [_provider()]))["sources"] == ["https://e.com/spec"]


def test_a_revise_note_naming_the_id_without_a_cite_clears_it_as_degraded(tmp_path):
    _context(tmp_path, notes="game-dev/G1 is fine, proceed degraded")
    _prose_gap(tmp_path)
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["via"] == "revise_note_degraded" and row["sources"] == []
    assert "none held: proceeding degraded" in _sources_text(tmp_path)


def test_a_revise_note_naming_the_bare_id_without_a_cite_clears_it(tmp_path):
    _context(tmp_path, notes="- G1: proceed degraded")
    _prose_gap(tmp_path)
    assert _carried_ok(_run(tmp_path, [_provider()]))["via"] == "revise_note_degraded"


def test_a_cite_in_another_note_entry_is_not_borrowed_by_a_commission_named_elsewhere(tmp_path):
    _context(tmp_path, notes="game-dev/G1 is fine\n\nunrelated: see docs/notes/other.md")
    _prose_gap(tmp_path)
    row = _carried_ok(_run(tmp_path, [_provider()]))
    assert row["via"] == "revise_note_degraded" and row["sources"] == []


def test_a_revise_section_that_names_no_commission_clears_nothing(tmp_path):
    _context(tmp_path, notes="proceed degraded, nothing else to add")
    _prose_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["carried"] == []


def test_a_note_naming_another_commission_id_does_not_answer_this_one(tmp_path):
    _context(tmp_path, notes="game-dev/G12 and G2 settled per docs/notes/answer.md")
    _prose_gap(tmp_path)
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"


def test_a_thin_corpus_commission_on_a_degraded_lane_is_waived_and_reported(tmp_path, monkeypatch):
    calls = _lane(monkeypatch, True)
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"), ("G2", "D2")))
    _put(tmp_path, "game-dev", found=_found(thin=True), basis=basis)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert sorted(w["id"] for w in out["waived"]) == ["game-dev/G1", "game-dev/G2"]
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", "rag_degraded")]
    assert "degraded or mid-index" in out["skipped"][0]["message"]
    assert len(calls) == 1


def test_a_thin_corpus_commission_on_a_healthy_lane_still_blocks(tmp_path, monkeypatch):
    _lane(monkeypatch, False)
    _put(tmp_path, "game-dev", found=_found(thin=True),
         basis=_basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),)))
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"] and "waived" not in out


def test_a_degraded_lane_waives_nothing_for_a_provider_with_no_thin_corpus_row(tmp_path, monkeypatch):
    calls = _lane(monkeypatch, True)
    _gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"]
    assert calls == []


def test_an_unreadable_lane_health_is_not_a_waiver_and_the_thin_corpus_still_blocks(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import stage_rag_gate_op

    def _boom(root):
        raise OSError("health unreadable")

    monkeypatch.setattr(stage_rag_gate_op, "_semantic_lane_down", _boom)
    _put(tmp_path, "game-dev", found=_found(thin=True),
         basis=_basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),)))
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"] and "waived" not in out


def _health(tmp_path, monkeypatch, record=None, raw_state=None):
    home = tmp_path / "settings-home"
    rag = home / "project-rag"
    rag.mkdir(parents=True)
    (rag / "served-repos.json").write_text(json.dumps({"repos": [{"slug": "demo", "root": str(tmp_path)}]}))
    (rag / "corpus-state.json").write_text(raw_state if raw_state is not None else json.dumps({"repos": {"demo": record}}))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))


def _thin_gap(tmp_path):
    _put(tmp_path, "game-dev", found=_found(thin=True),
         basis=_basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),)))


def _waived_ok(out):
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert out["waived"] == [{"id": "game-dev/G1", "plugin": "game-dev", "reason": "lane_degraded"}]


@pytest.mark.parametrize("record", [
    {"semantic_search": {"verdict": "ok", "indexed_files": 0, "eligible_files": 0}},
    {"semantic_search": {"verdict": "indexing", "indexed_files": 0, "eligible_files": 0}},
    {},
])
def test_a_mid_recount_index_waives_a_thin_corpus_commission_at_default_arguments(tmp_path, monkeypatch, record):
    _health(tmp_path, monkeypatch, record)
    _thin_gap(tmp_path)
    _waived_ok(_run(tmp_path, [_provider()]))


def test_a_health_record_the_recount_is_rewriting_waives_a_thin_corpus_commission(tmp_path, monkeypatch):
    _health(tmp_path, monkeypatch, raw_state='{"repos": {"demo": {"corpus_hea')
    _thin_gap(tmp_path)
    _waived_ok(_run(tmp_path, [_provider()]))


def test_a_healthy_index_does_not_waive_a_thin_corpus_commission(tmp_path, monkeypatch):
    ok = {"state": "ok", "reason": "ready", "checked_at": "2999-01-01T00:00:00Z"}
    _health(tmp_path, monkeypatch, {"corpus_health": {"semantic_served_set": ok},
                                    "semantic_search": {"verdict": "ok", "indexed_files": 880, "eligible_files": 880}})
    _thin_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and out["gap_ids"] == ["game-dev/G1"] and "waived" not in out


def test_a_missing_health_record_is_still_not_a_waiver(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-such-home"))
    _thin_gap(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and "waived" not in out


def test_a_lineage_cycle_terminates_and_degrades_to_found_missing(tmp_path):
    _link(tmp_path, resumed_from=PRIOR)
    (tmp_path / "state" / "warp" / PRIOR).mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "warp" / PRIOR / "run.json").write_text(json.dumps({"resumed_from": RUN}))
    assert _found_missing(_run(tmp_path, [_provider()]))


def test_a_degraded_addon_with_missing_answers_and_no_band_proof_still_halts_ue_bands_unsearched(tmp_path, monkeypatch):
    _ue_repo(monkeypatch)
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    out = _addon_run(tmp_path, {**_found(ADDON), "rag_degraded": "x"}, basis=gap, answers=True)
    assert (out["verdict"], out["cause"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_UE_BANDS_UNSEARCHED)


def test_ensure_run_basis_publishes_a_staged_provider_basis_with_qualified_ids(tmp_path):
    _put(tmp_path, "project-rag-ue-addon", basis=_basis())
    written = gate.ensure_run_basis(_run_dir(tmp_path), tmp_path)
    assert written == f"state/warp/{RUN}/corpus-basis.md"
    parsed = gate._check_basis((_run_dir(tmp_path) / "corpus-basis.md").read_bytes())
    assert list(parsed["sections"]) == [f"{UE_ADDON}/D1"]


def test_ensure_run_basis_never_overwrites_a_run_level_basis(tmp_path):
    _put(tmp_path, "project-rag-ue-addon", basis=_basis())
    (_run_dir(tmp_path) / "corpus-basis.md").write_text("keep me")
    assert gate.ensure_run_basis(_run_dir(tmp_path), tmp_path) is None
    assert (_run_dir(tmp_path) / "corpus-basis.md").read_text() == "keep me"


def test_ensure_run_basis_skips_a_malformed_or_absent_staged_basis_without_raising(tmp_path):
    assert gate.ensure_run_basis(_run_dir(tmp_path), tmp_path) is None
    _put(tmp_path, "project-rag-ue-addon", basis="not a basis")
    assert gate.ensure_run_basis(_run_dir(tmp_path), tmp_path) is None
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_ensure_run_basis_merges_only_the_conforming_providers(tmp_path):
    _put(tmp_path, "game-dev", basis=_basis())
    _put(tmp_path, "project-rag-ue-addon", basis=_basis(decisions=(("D2", "high"),)))
    _put(tmp_path, "zz-bad", basis="junk")
    assert gate.ensure_run_basis(_run_dir(tmp_path), tmp_path)
    parsed = gate._check_basis((_run_dir(tmp_path) / "corpus-basis.md").read_bytes())
    assert list(parsed["sections"]) == ["game-dev/D1", f"{UE_ADDON}/D2"]


def test_ensure_run_basis_a7a59b_staged_basis_present_run_root_basis_absent(tmp_path):
    _put(tmp_path, "project-rag-ue-addon", basis=_basis())
    run = _run_dir(tmp_path)
    assert (run / f"pre-planning/{UE_ADDON}/corpus-basis.md").is_file()
    assert not (run / "corpus-basis.md").exists()
    assert gate.ensure_run_basis(run, tmp_path) == f"state/warp/{RUN}/corpus-basis.md"
    assert gate._check_basis((run / "corpus-basis.md").read_bytes())["sections"].keys() == {f"{UE_ADDON}/D1"}


def _publish(root, providers=None, **over):
    params = {"run_id": RUN, "slot": "pre-planning", "publish_staged": True, **over}
    if providers is not None:
        params["providers"] = providers
    return gate._handler(params, repo_root=root)


def test_publish_staged_merges_the_staged_bases_with_qualified_ids(tmp_path):
    _put(tmp_path, "game-dev", basis=_basis())
    _put(tmp_path, "project-rag-ue-addon", basis=_basis(decisions=(("D2", "high"),)))
    out = _publish(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["published"] == f"state/warp/{RUN}/corpus-basis.md"
    parsed = gate._check_basis((_run_dir(tmp_path) / "corpus-basis.md").read_bytes())
    assert list(parsed["sections"]) == ["game-dev/D1", f"{UE_ADDON}/D2"]


def test_publish_staged_keeps_an_existing_run_level_basis(tmp_path):
    _put(tmp_path, "game-dev", basis=_basis())
    (_run_dir(tmp_path) / "corpus-basis.md").write_text("keep me")
    out = _publish(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["published"] is None
    assert (_run_dir(tmp_path) / "corpus-basis.md").read_text() == "keep me"


def test_publish_staged_with_malformed_or_absent_bases_is_ok_and_publishes_nothing(tmp_path):
    out = _publish(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["published"] is None
    _put(tmp_path, "game-dev", basis="not a basis")
    out = _publish(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and out["published"] is None
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_publish_staged_never_halts_for_an_uninstalled_provider_or_missing_sizing(tmp_path):
    _put(tmp_path, "game-dev", basis=_basis())
    out = _publish(tmp_path, [_provider(missing=True)])
    assert out["verdict"] == "ok" and out["published"] == f"state/warp/{RUN}/corpus-basis.md"
    out = _publish(tmp_path)
    assert out["verdict"] == "ok" and out["cause"] is None
    from coordinator_core.ops.dispatch_emit.pipeline_run import halted_rel

    assert not (tmp_path / halted_rel(RUN)).exists()


def test_publish_staged_still_refuses_an_unsafe_run_id_and_applies_only_to_pre_planning(tmp_path):
    assert _publish(tmp_path, [_provider()], run_id="../x")["verdict"] == "refused"
    _put(tmp_path, "game-dev", basis=_basis())
    out = _publish(tmp_path, [_provider()], slot="end-of-run")
    assert "published" not in out
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def _mark_not_needed(root: Path, reason: str = "plan does not cite it") -> None:
    key = gate._question_key({"plugin": "game-dev", "question": "q"})
    path = _run_dir(root) / "pre-planning" / "research-leg" / "dispositions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({key: {"commission_id": "game-dev/G1", "disposition": "not_needed", "reason": reason}}))


@pytest.mark.parametrize("answers", [False, True])
def test_a_not_needed_mark_the_plan_does_not_cite_replies_ok_with_the_id_under_not_needed(tmp_path, answers):
    _gap(tmp_path)
    _mark_not_needed(tmp_path)
    out = _run(tmp_path, [_provider()], answers=answers, plan_text="a plan about something else, G1 of another run")
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["not_needed"] == [{"id": "game-dev/G1", "reason": "plan does not cite it"}]
    assert [s["cause"] for s in out["skipped"]] == [ac.BELT_SKIP_COMMISSION_NOT_NEEDED]
    assert not answers or "game-dev/G1" not in out.get("answered_ids", [])
    assert answers or (out["commissions"] == [] and out["gap_ids"] == [])


def test_a_not_needed_mark_is_honoured_when_no_plan_text_is_passed(tmp_path):
    _gap(tmp_path)
    _mark_not_needed(tmp_path)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and [n["id"] for n in out["not_needed"]] == ["game-dev/G1"]


@pytest.mark.parametrize("answers", [False, True])
@pytest.mark.parametrize("cited", ["game-dev/G1", "game-dev/D2"])
def test_a_marked_commission_the_plan_names_is_still_issued_or_flagged(tmp_path, answers, cited):
    _gap(tmp_path)
    _mark_not_needed(tmp_path)
    out = _run(tmp_path, [_provider()], answers=answers, plan_text=f"this plan depends on {cited} directly")
    assert out["cause"] is None and "not_needed" not in out
    if answers:
        _flagged(out, "game-dev/G1")
    else:
        assert out["verdict"] == gate.VERDICT_RESEARCH_LEG
        assert [c["id"] for c in out["commissions"]] == ["game-dev/G1"]


def test_an_unmarked_commission_still_replies_research_leg_with_a_plan_text(tmp_path):
    _gap(tmp_path)
    out = _run(tmp_path, [_provider()], plan_text="unrelated")
    assert out["verdict"] == gate.VERDICT_RESEARCH_LEG and "not_needed" not in out


def test_a_non_string_plan_text_is_refused(tmp_path):
    _gap(tmp_path)
    out = _run(tmp_path, [_provider()], plan_text=3)
    assert out["verdict"] == "refused" and "plan_text" in out["error"]


_INHERITED_Q = "skin and iris binding"


def _parent_issued(root: Path) -> None:
    """A lineage parent whose research leg was issued for G1 and never answered."""
    _asked(root, {"G1": _INHERITED_Q}, run=PRIOR)
    key = gate._question_key({"plugin": "game-dev", "question": _INHERITED_Q})
    answers = root / "state" / "warp" / PRIOR / "pre-planning" / "research-leg"
    answers.mkdir(parents=True, exist_ok=True)
    (answers / "issued.json").write_text(json.dumps({"game-dev/G1": key}))


@pytest.mark.parametrize("field,value", [("resumed_from", PRIOR), ("adopted_from", [PRIOR]), ("supersedes", PRIOR)])
def test_a_chained_successor_reissues_an_inherited_unanswered_commission_then_flags_with_next_action(tmp_path, field, value):
    _parent_issued(tmp_path)
    _link(tmp_path, **{field: value})
    own = _run_dir(tmp_path) / "pre-planning" / "research-leg"
    assert not (own / "issued.json").exists()
    out = _run(tmp_path, [_provider()], answers=True)
    assert out["verdict"] == "research_leg" and out["cause"] is None and out["gap_ids"] == ["game-dev/G1"]
    assert list(json.loads((own / "issued.json").read_text())) == ["game-dev/G1"]
    again = _run(tmp_path, [_provider()], answers=True)
    _flagged(again, "game-dev/G1")
    action = again["next_action"]
    assert isinstance(action, str) and action
    assert "state/warp/" + RUN + "/pre-planning/research-leg/game-dev__G1.json" in action
    assert "research_belt_answers=true" in action
    _answer(tmp_path, "game-dev/G1")
    assert _run(tmp_path, [_provider()], answers=True)["verdict"] == "ok"


def test_an_unissued_commission_with_no_lineage_issue_is_flagged_without_reissue(tmp_path):
    _asked(tmp_path, {"G1": _INHERITED_Q})
    _link(tmp_path, resumed_from=PRIOR)
    out = _flagged(_run(tmp_path, [_provider()], answers=True), "game-dev/G1")
    assert out["next_action"]


_PRECURSOR_QS = {"G1": "skin binding", "G2": "iris binding", "G3": "head checks", "G4": "teeth pose"}


def _precursor_answered_by_id_only(root: Path, link: dict, issued: bool = True) -> None:
    """A precursor that issued G1-G4 and filed each answer under its id only: no `by-question/` mirror."""
    _asked(root, _PRECURSOR_QS, run=PRIOR)
    answers = root / "state" / "warp" / PRIOR / "pre-planning" / "research-leg"
    answers.mkdir(parents=True, exist_ok=True)
    keys = {f"game-dev/{g}": gate._question_key({"plugin": "game-dev", "question": q}) for g, q in _PRECURSOR_QS.items()}
    for cid in keys:
        doc = {"schema": "research-answer", "commission_id": cid, "answer": f"answer {cid}", "cites": ["https://e.com/x"]}
        (answers / (cid.replace("/", "__") + ".json")).write_text(json.dumps(doc))
    if issued:
        (answers / "issued.json").write_text(json.dumps(keys))
    _link(root, **link)


@pytest.mark.parametrize("answers", [False, True])
@pytest.mark.parametrize("link", [{"resumed_from": PRIOR}, {"sizing_rel": DSIZING}])
def test_a_refire_carries_precursor_answers_filed_only_by_id_and_issues_no_commission(tmp_path, answers, link):
    _precursor_answered_by_id_only(tmp_path, link)
    if "sizing_rel" in link:
        _sizing_link(tmp_path, PRIOR)
    _asked(tmp_path, _PRECURSOR_QS)
    out = _run(tmp_path, [_provider()], answers=answers)
    assert out["verdict"] == "ok" and out["cause"] is None, out
    assert sorted(out["answered_ids"]) == sorted(f"game-dev/{g}" for g in _PRECURSOR_QS)
    assert answers or out["commissions"] == []
    assert "unanswered" not in out and not (_run_dir(tmp_path) / "pre-planning" / "research-leg" / "issued.json").exists()
    assert "answer game-dev/G3" in (_run_dir(tmp_path) / "corpus-basis.md").read_text()


def test_a_precursor_answer_is_carried_by_question_when_the_refire_renumbers(tmp_path):
    _precursor_answered_by_id_only(tmp_path, {"resumed_from": PRIOR})
    _asked(tmp_path, {"G1": _PRECURSOR_QS["G4"], "G2": _PRECURSOR_QS["G3"], "G3": _PRECURSOR_QS["G2"], "G4": _PRECURSOR_QS["G1"]})
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "ok" and len(out["answered_ids"]) == 4, out
    assert "answer game-dev/G4" in (_run_dir(tmp_path) / "corpus-basis.md").read_text().split("### game-dev/G1")[1]


def test_a_precursor_id_file_with_no_issued_record_is_not_carried(tmp_path):
    _precursor_answered_by_id_only(tmp_path, {"resumed_from": PRIOR}, issued=False)
    _asked(tmp_path, _PRECURSOR_QS)
    out = _run(tmp_path, [_provider()])
    assert out["verdict"] == "research_leg" and len(out["gap_ids"]) == 4


def test_the_issued_record_is_what_carries_a_precursor_id_only_answer(tmp_path, monkeypatch):
    _precursor_answered_by_id_only(tmp_path, {"resumed_from": PRIOR})
    _asked(tmp_path, _PRECURSOR_QS)
    monkeypatch.setattr(gate, "_answer_by_issued_id", lambda dirs, key: None)
    assert _run(tmp_path, [_provider()])["verdict"] == "research_leg"
    monkeypatch.undo()
    assert _run(tmp_path, [_provider()])["verdict"] == "ok"


def test_a_plan_citing_the_basis_by_qualified_id_but_not_this_commission_drops_it_and_records_the_mark(tmp_path):
    _gap(tmp_path)
    plan = "rows rest on game-dev/D1 and game-dev/D3; the comparison was cut"
    out = _run(tmp_path, [_provider()], plan_text=plan)
    assert out["verdict"] == "ok" and [n["id"] for n in out["not_needed"]] == ["game-dev/G1"]
    assert out["commissions"] == []
    marks = json.loads((_run_dir(tmp_path) / "pre-planning" / "research-leg" / "dispositions.json").read_text())
    (mark,) = marks.values()
    assert mark["disposition"] == "not_needed" and mark["commission_id"] == "game-dev/G1" and mark["reason"]


@pytest.mark.parametrize("cited", ["game-dev/G1", "game-dev/D2"])
def test_a_plan_citing_the_commission_or_its_decision_keeps_the_halt(tmp_path, cited):
    _gap(tmp_path)
    out = _run(tmp_path, [_provider()], plan_text=f"rests on game-dev/D1 and {cited}")
    assert out["verdict"] == gate.VERDICT_RESEARCH_LEG and "not_needed" not in out
    assert not (_run_dir(tmp_path) / "pre-planning" / "research-leg" / "dispositions.json").exists()
