"""dispatch.research_belt_gate: typed halts, derived insufficiency, merge and write of the run-level files."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

RUN = "warp-2026-11-30-belt-aaaaaa"
SIZING = "state/sizings/2026-11/s.yaml"
HOLO = "game-dev:ue-corpus-checker"
ADDON = "example-retrieval-repo-ue-addon:ue-research-belt"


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


def test_missing_agent_halts_agent_missing_before_reading_files(tmp_path):
    out = _run(tmp_path, [_provider(missing=True)])
    assert (out["verdict"], out["cause"], out["plugin"]) == (ac.HALT_RESEARCH_BELT, ac.BELT_CAUSE_AGENT_MISSING, "game-dev")
    assert not _run_dir(tmp_path).exists()


def test_no_providers_is_ok_and_writes_nothing(tmp_path):
    for slot in ("pre-planning", "end-of-run"):
        assert _run(tmp_path, [], slot=slot)["verdict"] == "ok"
    assert not _run_dir(tmp_path).exists()


def test_json_missing_is_output_missing(tmp_path):
    _put(tmp_path, "game-dev", basis=_basis())
    out = _run(tmp_path, [_provider()])
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MISSING and out["plugin"] == "game-dev"
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


@pytest.mark.parametrize("raw", ["", "not json", "[]", json.dumps({**_found(), "extra": 1}),
                                 json.dumps(_found(findings=False)), json.dumps(_found(agent="other:agent")),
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


def test_low_confidence_or_commission_is_knowledge_gap_carrying_commissions(tmp_path):
    basis = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    _put(tmp_path, "game-dev", found=_found(), basis=basis)
    out = _run(tmp_path, [_provider()])
    assert out["cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP and out["plugin"] == "game-dev"
    assert out["low_confidence_ids"] == ["game-dev/D2"] and out["gap_ids"] == ["game-dev/G1"]
    assert out["commissions"][0]["decision_id"] == "game-dev/D2"
    assert out["decision_ids"] == ["game-dev/D1", "game-dev/D2"]
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_a_research_run_carries_a_gap_forward_and_halts_only_on_an_unreachable_source(tmp_path):
    gap = _basis(decisions=(("D1", "high"), ("D2", "low")), commissions=(("G1", "D2"),))
    prov = [_provider()]
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "netphys.h").write_text("x")
    _put(tmp_path, "game-dev", found=_found(), basis=gap.replace("suggested_sources: [b]", "suggested_sources: [vendor/netphys.h]"))
    out = _run(tmp_path, prov, research=True)
    assert out["verdict"] == "ok" and out["cause"] is None
    assert out["gap_ids"] == ["game-dev/G1"] and out["commissions"][0]["question"] == "q"
    assert (_run_dir(tmp_path) / "corpus-basis.md").is_file()
    assert _run(tmp_path, prov)["cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP
    url = gap.replace("suggested_sources: [b]", "suggested_sources: ['https://example.com/spec']")
    _put(tmp_path, "game-dev", found=_found(), basis=url)
    assert _run(tmp_path, prov, research=True)["verdict"] == "ok"
    _put(tmp_path, "game-dev", found=_found(), basis=gap)
    nowhere = _run(tmp_path, prov, research=True)
    assert nowhere["cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP and "no reachable source" in nowhere["message"]


def test_cross_cutting_commission_alone_is_a_gap(tmp_path):
    _put(tmp_path, "game-dev", found=_found(), basis=_basis(commissions=(("G1", "null"),)))
    assert _run(tmp_path, [_provider()])["cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP


def test_building_run_without_any_basis_halts_but_research_run_does_not(tmp_path):
    _put(tmp_path, "example-retrieval-repo-ue-addon", found=_found(agent=ADDON))
    prov = [_provider("example-retrieval-repo-ue-addon", ADDON)]
    out = _run(tmp_path, prov)
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MISSING
    ok = _run(tmp_path, prov, research=True)
    assert ok["verdict"] == "ok"
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()


def test_a_json_only_provider_with_a_stray_free_form_basis_is_ok_and_basis_owing_one_still_halts(tmp_path):
    only = {**_provider("example-retrieval-repo-ue-addon", ADDON), "output_contract": "json-only"}
    _put(tmp_path, "example-retrieval-repo-ue-addon", found=_found(agent=ADDON), basis="# gap report\nverdict: free-form\n")
    out = _run(tmp_path, [only])
    assert out["verdict"] == "ok" and out["cause"] is None
    assert not (_run_dir(tmp_path) / "corpus-basis.md").exists()
    assert (_run_dir(tmp_path) / "research-found-material.json").is_file()
    owing = {**only, "output_contract": "json-and-basis"}
    bad = _run(tmp_path, [owing])
    assert bad["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED
    assert "corpus-basis.md" in bad["message"]
    default = _run(tmp_path, [_provider("example-retrieval-repo-ue-addon", ADDON)])
    assert default["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED


def test_a_json_only_provider_beside_a_basis_owing_one_leaves_the_basis_to_the_owing_one(tmp_path):
    only = {**_provider("example-retrieval-repo-ue-addon", ADDON), "output_contract": "json-only"}
    _put(tmp_path, "example-retrieval-repo-ue-addon", found=_found(agent=ADDON), basis="free form")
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
    _put(tmp_path, "example-retrieval-repo-ue-addon", found=_found(agent=ADDON, findings=False, thin=True))
    out = _run(tmp_path, [_provider("example-retrieval-repo-ue-addon", ADDON), _provider()])
    assert out["verdict"] == "ok"
    merged = json.loads((_run_dir(tmp_path) / "research-found-material.json").read_text())
    assert merged["producer"] == gate.MERGE_PRODUCER and merged["sizing"] == SIZING
    assert len(merged["findings"]) == 1 and len(merged["thin_corpus"]) == 1
    assert (_run_dir(tmp_path) / "pre-planning/game-dev/research-found-material.json").is_file()
    assert (_run_dir(tmp_path) / "pre-planning/example-retrieval-repo-ue-addon/research-found-material.json").is_file()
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
    assert out["cause"] == ac.BELT_CAUSE_KNOWLEDGE_GAP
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


def _ue(monkeypatch, value=True):
    from coordinator_core.ops.dispatch_emit import ue_mandatory_belt

    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _r: value)


def _end_report(root: Path, text: str, plugin="game-dev") -> None:
    d = root / "state" / "warp" / RUN / "end-of-run"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{plugin}.md").write_text(text)


def _end(root: Path, tshirt="M"):
    return gate._handler(
        {"run_id": RUN, "slot": "end-of-run", "providers": [_provider()], "sizing": SIZING, "tshirt": tshirt}, repo_root=root)


@pytest.mark.parametrize("kind", ["FINDING", "MISS"])
def test_a_ue_repo_at_m_halts_on_an_end_of_run_finding_or_miss(tmp_path, monkeypatch, kind):
    _ue(monkeypatch)
    _end_report(tmp_path, f"- PASS: a\n- {kind}: b drifted\n")
    out = _end(tmp_path)
    assert out["verdict"] == "research_belt" and out["cause"] == "alignment_finding"
    assert out["findings"] and out["findings"][0]["kind"] == kind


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
