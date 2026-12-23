"""Target done-ness readers for baton.close_report: each class, missing, unreadable, read-once."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops import baton_close_report_targets as t
import pytest


def _h(**kw):
    base = {"path": "state/handoffs/b.md", "status": "open", "predecessor": None,
            "governing_plan": None, "origin_plan_id": None, "sizing_object": None,
            "roadmap_id": None, "origin_goal_id": []}
    base.update(kw)
    return base


def _w(root: Path, rel: str, text: str, crlf: bool = False) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if crlf:
        text = text.replace("\n", "\r\n")
    p.write_bytes(text.encode("utf-8"))


def _run(root, **kw):
    return t.target_evidence(str(root), {"b": _h(**kw)}).get("b")


def test_plan_done_not_done_missing_unreadable(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\ntitle: x\nstatus: implemented  # note\n---\nbody\n")
    _w(tmp_path, "docs/plans/b.md", "---\nstatus: draft\n---\n")
    _w(tmp_path, "docs/plans/c.md", "---\ntitle: x\n---\n")
    for name, done, status in (("a", True, "implemented"), ("b", False, "draft"), ("c", False, None)):
        (ev,) = _run(tmp_path, governing_plan=f"docs/plans/{name}.md")
        assert (ev["class"], ev["done"], ev["target_status"]) == ("plan", done, status)
    (ev,) = _run(tmp_path, governing_plan="docs/plans/zz.md")
    assert ev["target_status"] == t.STATUS_MISSING and not ev["done"]


def test_plan_landed_is_not_done(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: landed\n---\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] == "landed" and ev["done"] is False


def test_archived_governing_plan_resolves_with_archived_status(tmp_path: Path) -> None:
    _w(tmp_path, "archive/specs/2026-09/a.md", "---\nstatus: implemented\n---\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert (ev["target_path"], ev["target_status"], ev["done"]) == ("docs/plans/a.md", "implemented", True)


def test_live_plan_wins_over_archived_copy(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: draft\n---\n")
    _w(tmp_path, "archive/specs/2026-09/a.md", "---\nstatus: implemented\n---\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] == "draft" and ev["done"] is False


def test_plan_in_neither_place_still_target_missing(tmp_path: Path) -> None:
    _w(tmp_path, "archive/specs/2026-09/other.md", "---\nstatus: implemented\n---\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] == t.STATUS_MISSING and ev["done"] is False


def test_archived_plan_resolved_by_origin_plan_id(tmp_path: Path) -> None:
    _w(tmp_path, "archive/specs/2026-09/a.md", "---\nplan_id: pln-a\nstatus: implemented\n---\n")
    (ev,) = _run(tmp_path, origin_plan_id="pln-a")
    assert (ev["target_path"], ev["done"]) == ("docs/plans/a.md", True)


def test_open_permission_error_reads_unreadable_not_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\n---\n")

    def deny(file, *a, **k):
        raise PermissionError(13, "denied", str(file))

    monkeypatch.setattr(t, "_read_prefix", deny)
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] == t.STATUS_UNREADABLE == "target_unreadable"
    assert ev["done"] is False


def test_legacy_unfenced_prose_status_is_none_not_done(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "# Plan\n\n> **Status:** SHIPPED\n\nbody\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] is None and ev["done"] is False


def test_plan_status_outside_frontmatter_ignored(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\ntitle: x\n---\nstatus: landed\n")
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] is None and not ev["done"]


def test_sizing_done_and_indented_status_ignored(tmp_path: Path) -> None:
    _w(tmp_path, "state/sizings/a.yaml", "schema: s\nstatus: shipped  # draft | sized\n")
    _w(tmp_path, "state/sizings/b.yaml", "schema: s\nem_analysis:\n  status: shipped\n")
    (ev,) = _run(tmp_path, sizing_object="state/sizings/a.yaml")
    assert ev["done"] and ev["target_status"] == "shipped"
    (ev,) = _run(tmp_path, sizing_object="state/sizings/b.yaml")
    assert not ev["done"] and ev["target_status"] is None


def test_roadmap_done_and_not_done(tmp_path: Path) -> None:
    _w(tmp_path, "state/roadmap/r1/OVERVIEW.md", "---\nroadmap_id: r1\nstatus: shipped\n---\n")
    _w(tmp_path, "state/roadmap/r2/OVERVIEW.md", "---\nstatus: final-approved\n---\n")
    (ev,) = _run(tmp_path, roadmap_id="r1")
    assert ev["done"] and ev["target_path"] == "state/roadmap/r1/OVERVIEW.md"
    (ev,) = _run(tmp_path, roadmap_id="r2")
    assert not ev["done"]
    (ev,) = _run(tmp_path, roadmap_id="nope")
    assert ev["target_status"] == t.STATUS_MISSING
    (ev,) = _run(tmp_path, roadmap_id="../x")
    assert not ev["done"]


def test_goal_resolved_by_id_field_not_filename(tmp_path: Path) -> None:
    _w(tmp_path, "state/goals/2026-07-10-file-name.yaml",
       'schema: goal\nid: "goal-a"\nstatus: active\n')
    evs = _run(tmp_path, origin_goal_id=["goal-a", "goal-zz"])
    assert evs[0]["target_path"] == "state/goals/2026-07-10-file-name.yaml"
    assert evs[0]["target_status"] == "active" and not evs[0]["done"]
    assert evs[1]["target_status"] == t.STATUS_MISSING


def test_goal_done_when_vocabulary_names_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t, "GOAL_DONE", frozenset({"achieved"}))
    _w(tmp_path, "state/goals/g.yaml", "id: goal-a\nstatus: achieved\n")
    (ev,) = _run(tmp_path, origin_goal_id=["goal-a"])
    assert ev["done"]


def test_origin_plan_id_resolved_through_plan_id_pass(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", '---\nplan_id: "pln-1"\nstatus: implemented\n---\n')
    (ev,) = _run(tmp_path, origin_plan_id="pln-1")
    assert ev["field"] == "origin_plan_id" and ev["target_path"] == "docs/plans/a.md" and ev["done"]
    (ev,) = _run(tmp_path, origin_plan_id="pln-missing")
    assert ev["target_status"] == t.STATUS_MISSING and not ev["done"]


def test_same_plan_by_both_fields_yields_one_item(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", '---\nplan_id: pln-1\nstatus: implemented\n---\n')
    evs = _run(tmp_path, governing_plan="docs/plans/a.md", origin_plan_id="pln-1")
    assert len(evs) == 1


def test_crlf_records(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\n---\n", crlf=True)
    _w(tmp_path, "state/sizings/a.yaml", "status: shipped\n", crlf=True)
    assert _run(tmp_path, governing_plan="docs/plans/a.md")[0]["done"]
    assert _run(tmp_path, sizing_object="state/sizings/a.yaml")[0]["done"]


def test_quoted_status_unquoted(tmp_path: Path) -> None:
    _w(tmp_path, "state/sizings/a.yaml", "status: 'shipped'\n")
    assert _run(tmp_path, sizing_object="state/sizings/a.yaml")[0]["done"]


def test_target_cited_by_two_batons_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\n---\n")
    opened: list[str] = []
    real = t._read_prefix

    def spy(file, *a, **k) -> bytes:
        opened.append(str(file))
        return real(file, *a, **k)

    monkeypatch.setattr(t, "_read_prefix", spy)
    heads = {"b1": _h(governing_plan="docs/plans/a.md"), "b2": _h(governing_plan="docs/plans/a.md")}
    out = t.target_evidence(str(tmp_path), heads)
    assert len(out["b1"]) == len(out["b2"]) == 1
    assert sum(p.endswith("a.md") for p in opened) == 1


def test_no_citation_absent_and_path_escape_not_read(tmp_path: Path) -> None:
    assert t.target_evidence(str(tmp_path), {"b": _h()}) == {}
    (ev,) = _run(tmp_path, governing_plan="../outside.md")
    assert ev["target_status"] == t.STATUS_MISSING


def _batons(root, **by_rel):
    heads = {rel: _h(path=rel, **kw) for rel, kw in by_rel.items()}
    return t.target_evidence(str(root), heads)


B1 = "state/handoffs/b1.md"
B2 = "state/handoffs/b2.md"


def test_reverse_deliverable_implemented_and_landed(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", '---\nstatus: implemented\ndeliverable_id: "dlv-x"\n---\n')
    out = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})
    (ev,) = out[B1]
    assert ev["field"] == "plan.deliverable_id" and ev["done"] and ev["target_path"] == "docs/plans/a.md"
    _w(tmp_path, "docs/plans/a.md", '---\nstatus: landed\ndeliverable_id: "dlv-x"\n---\n')
    (ev,) = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})[B1]
    assert ev["target_status"] == "landed" and ev["done"] is False


def test_reverse_predecessor_handoff_incl_backslash_and_crlf(tmp_path: Path) -> None:
    backslashed = B1.replace("/", chr(92))
    _w(tmp_path, "docs/plans/a.md",
       f"---\nstatus: implemented\npredecessor_handoff: {backslashed}\n---\n", crlf=True)
    (ev,) = _batons(tmp_path, **{B1: {}})[B1]
    assert ev["field"] == "plan.predecessor_handoff" and ev["done"]
    assert B2 not in _batons(tmp_path, **{B2: {}})


def test_reverse_spinoff_gains_deliverable_item(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    (ev,) = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x", "kind": "spinoff"}})[B1]
    assert ev["field"] == "plan.deliverable_id" and ev["done"]


def test_reverse_two_plans_one_deliverable_yield_two_items(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    _w(tmp_path, "docs/plans/b.md", "---\nstatus: draft\ndeliverable_id: dlv-x\n---\n")
    evs = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})[B1]
    assert sorted(e["done"] for e in evs) == [False, True]


def test_reverse_deliverable_shared_by_two_batons_gives_no_item(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    assert _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}, B2: {"deliverable_id": "dlv-x"}}) == {}


def test_reverse_forward_and_reverse_to_same_plan_dedupe_and_open_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nplan_id: pln-1\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    _w(tmp_path, "docs/plans/c.md", "---\nstatus: draft\n---\n")
    opened: list[str] = []
    real = t._read_prefix

    def spy(file, *a, **k) -> bytes:
        opened.append(str(file))
        return real(file, *a, **k)

    monkeypatch.setattr(t, "_read_prefix", spy)
    out = _batons(tmp_path, **{B1: {"governing_plan": "docs/plans/a.md", "deliverable_id": "dlv-x",
                                    "origin_plan_id": "pln-1"}})
    assert len(out[B1]) == 1
    plan_opens = [p for p in opened if p.replace("\\", "/").endswith(".md")]
    assert len(plan_opens) == len(set(plan_opens)) == 2


def test_reverse_long_frontmatter_closing_fence_past_first_read(tmp_path: Path) -> None:
    pad = "".join(f"k{i}: {'x' * 60}\n" for i in range(80))
    _w(tmp_path, "docs/plans/a.md", f"---\n{pad}status: implemented\ndeliverable_id: dlv-x\n---\n")
    (ev,) = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})[B1]
    assert ev["done"]


def test_plan_frontmatter_cuts_at_closing_fence_variants(tmp_path: Path) -> None:
    body = "status: x\n  ---\nbody ---\n"
    cases = {
        "crlf": ("---\r\nstatus: a\r\n---\r\nstatus: b\r\n", ["status: a"]),
        "blank_padded_fence": ("---\nstatus: a\n --- \t\nstatus: b\n", ["status: a"]),
        "dashes_inside_value": ("---\nnote: a --- b\nstatus: a\n---\nstatus: b\n", ["note: a --- b", "status: a"]),
        "no_closing_fence": ("---\nstatus: a\nstatus: b\n", ["status: a", "status: b"]),
        "unfenced": (body, ["status: x", "  ---", "body ---"]),
    }
    for name, (text, want) in cases.items():
        _w(tmp_path, f"docs/plans/{name}.md", text)
        assert t._plan_frontmatter(str(tmp_path / "docs/plans" / f"{name}.md")) == [
            ln.rstrip("\r") for ln in want
        ], name


def test_plan_frontmatter_unfenced_keeps_first_window(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "# Plan\n" + "x\n" * 3000 + "status: implemented\n")
    lines = t._plan_frontmatter(str(tmp_path / "docs/plans/a.md"))
    assert "status: implemented" not in lines


SZ = "state/sizings/s.yaml"


def _sizing_tree(root, plan_status: str = "implemented", with_plan: bool = True, extra_sizing_naming_b1: bool = False) -> None:
    _w(root, SZ, f"schema: sizing-object\nscout_evidence:\n  - {B1}\n")
    if with_plan:
        _w(root, "docs/plans/p.md", f'---\nstatus: {plan_status}\nsizing_object: "{SZ}"\n---\n')
    if extra_sizing_naming_b1:
        _w(root, "state/sizings/s2.yaml", f"baton: {B1}\n")
        _w(root, "docs/plans/q.md", '---\nstatus: implemented\nsizing_object: "state/sizings/s2.yaml"\n---\n')


def test_sizing_hop_baton_named_by_sizing_gains_plan_item(tmp_path: Path) -> None:
    _sizing_tree(tmp_path)
    (ev,) = _batons(tmp_path, **{B1: {}})[B1]
    assert ev["field"] == "plan.sizing_object" and ev["done"]
    assert ev["target_path"] == "docs/plans/p.md" and ev["target_status"] == "implemented"
    assert B2 not in _batons(tmp_path, **{B2: {}})


def test_sizing_hop_undelivered_plan_is_not_done(tmp_path: Path) -> None:
    _sizing_tree(tmp_path, plan_status="draft")
    (ev,) = _batons(tmp_path, **{B1: {}})[B1]
    assert ev["field"] == "plan.sizing_object" and ev["done"] is False


def test_sizing_hop_escaping_sizing_path_adds_none(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/p.md", '---\nstatus: implemented\nsizing_object: "../s.yaml"\n---\n')
    _w(tmp_path, "s.yaml", f"- {B1}\n")
    assert B1 not in _batons(tmp_path, **{B1: {}})


def test_sizing_hop_sizing_without_plan_adds_none(tmp_path: Path) -> None:
    _sizing_tree(tmp_path, with_plan=False)
    assert B1 not in _batons(tmp_path, **{B1: {}})


def test_sizing_hop_baton_named_by_two_sizings_adds_none(tmp_path: Path) -> None:
    _sizing_tree(tmp_path, extra_sizing_naming_b1=True)
    assert B1 not in _batons(tmp_path, **{B1: {}})


def test_archived_reverse_deliverable_gains_item(tmp_path: Path) -> None:
    _w(tmp_path, "archive/specs/2026-09/a.md", "---\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    (ev,) = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})[B1]
    assert (ev["field"], ev["target_path"], ev["done"]) == ("plan.deliverable_id", "docs/plans/a.md", True)


def test_archived_reverse_predecessor_and_sizing_join(tmp_path: Path) -> None:
    _w(tmp_path, SZ, f"baton: {B1}\n")
    _w(tmp_path, "archive/specs/2026-09/a.md", f"---\nstatus: implemented\npredecessor_handoff: {B2}\n---\n")
    _w(tmp_path, "archive/specs/2026-09/p.md", f'---\nstatus: implemented\nsizing_object: "{SZ}"\n---\n')
    (ev,) = _batons(tmp_path, **{B2: {}})[B2]
    assert ev["field"] == "plan.predecessor_handoff" and ev["done"]
    (ev,) = _batons(tmp_path, **{B1: {}})[B1]
    assert ev["field"] == "plan.sizing_object" and ev["target_path"] == "docs/plans/p.md" and ev["done"]


def test_archived_reverse_live_copy_wins(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", "---\nstatus: draft\ndeliverable_id: dlv-x\n---\n")
    _w(tmp_path, "archive/specs/2026-09/a.md", "---\nstatus: implemented\ndeliverable_id: dlv-x\n---\n")
    (ev,) = _batons(tmp_path, **{B1: {"deliverable_id": "dlv-x"}})[B1]
    assert ev["target_status"] == "draft" and ev["done"] is False


def test_sizing_prose_mention_adds_none(tmp_path: Path) -> None:
    _w(tmp_path, SZ, f"schema: sizing-object\npremise:\n  evidence: |\n    see {B1} for context\n"
                     f"finding: \"the baton {B1} is stale\"\n  note: {B1}\n")
    _w(tmp_path, "docs/plans/p.md", f'---\nstatus: implemented\nsizing_object: "{SZ}"\n---\n')
    assert B1 not in _batons(tmp_path, **{B1: {}})


def test_sizing_baton_key_still_joins(tmp_path: Path) -> None:
    _w(tmp_path, SZ, f'schema: sizing-object\nbaton: "{B1}"\n')
    _w(tmp_path, "docs/plans/p.md", f'---\nstatus: implemented\nsizing_object: "{SZ}"\n---\n')
    (ev,) = _batons(tmp_path, **{B1: {}})[B1]
    assert ev["field"] == "plan.sizing_object" and ev["done"]


def test_module_imports_no_yaml_or_subprocess() -> None:
    import ast

    tree = ast.parse(Path(t.__file__).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert not mods & {"yaml", "subprocess"}


def test_target_evidence_appends_run_item_after_sizing_item(tmp_path: Path) -> None:
    import json
    _w(tmp_path, "state/sizings/s.yaml", "status: draft\n")
    _w(tmp_path, "state/warp/r1/run.json", json.dumps({"sizing_rel": "state/sizings/s.yaml"}))
    _w(tmp_path, "docs/plans/p.md", _delivered_plan("implemented"))
    _w(tmp_path, ".coordinator-local/close-jobs/r1.workflow.json",
       json.dumps({"terminal_sha": "b" * 40, "plan_rel": "docs/plans/p.md"}))
    got = _run(tmp_path, kind="spinoff", sizing_object="state/sizings/s.yaml")
    assert [i["class"] for i in got] == ["sizing", "run"]
    assert got[1]["done"] is True and got[1]["target_status"] == "committed"
    assert got[1]["ship_ref"] == "d" * 40


def _delivered_plan(status, extra_row: str = "") -> str:
    return (f"---\nstatus: {status}\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
            f"- id: C1\n  title: t\n  disposition: coded\n  disposition_ref: {'d' * 40}\n{extra_row}```\n")


def test_implemented_plan_with_open_row_is_not_done_whichever_field_cites_it(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md",
       _delivered_plan("implemented", "- id: C2\n  title: u\n  disposition: open\n"))
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["target_status"] == "implemented" and ev["done"] is False and ev["ship_ref"] is None


def test_delivered_plan_item_carries_ship_ref(tmp_path: Path) -> None:
    _w(tmp_path, "docs/plans/a.md", _delivered_plan("implemented"))
    (ev,) = _run(tmp_path, governing_plan="docs/plans/a.md")
    assert ev["done"] is True and ev["ship_ref"] == "d" * 40


def test_target_evidence_open_non_spinoff_gets_no_run_item(tmp_path: Path) -> None:
    import json
    _w(tmp_path, "state/warp/r1/run.json", json.dumps({"sizing_rel": "state/sizings/s.yaml"}))
    got = _run(tmp_path, sizing_object="state/sizings/s.yaml", kind="build")
    assert all(i["class"] != "run" for i in got)


def _ac(tmp_path: Path, body: str) -> list[list[str]]:
    _w(tmp_path, "state/handoffs/b.md", "---\nstatus: open\n---\n" + body)
    return t._ac_citations(str(tmp_path), "state/handoffs/b.md")


def test_ac_citations_reads_the_ac_section_only(tmp_path: Path) -> None:
    body = (
        "## Todo\n- [ ] later\n\n## Acceptance Criteria\n"
        "- [x] AC-1 shipped in b96a0a2 and 2aef656\n- [X] AC-2 `c02cce8`\n\n## Notes\n- [ ] unrelated\n"
    )
    assert _ac(tmp_path, body) == [["b96a0a2", "2aef656"], ["c02cce8"]]


def test_ac_citations_refuses_partial_sha_less_and_fenced(tmp_path: Path) -> None:
    assert _ac(tmp_path, "## ACs\n- [x] one b96a0a2\n- [ ] two 2aef656\n") == []
    assert _ac(tmp_path, "## ACs\n- [x] one b96a0a2\n- [x] two effaced\n") == []
    assert _ac(tmp_path, "## ACs\n```\n- [x] one b96a0a2\n```\n") == []


def test_ac_citations_falls_back_to_ac_labelled_lines(tmp_path: Path) -> None:
    assert _ac(tmp_path, "- [x] AC-1 done 22daee2\n- [x] chore\n") == [["22daee2"]]


def test_resolve_commits_without_a_repo_resolves_nothing(tmp_path: Path) -> None:
    assert t._resolve_commits(str(tmp_path), {"b96a0a2"}) == {}


@pytest.mark.parametrize("cite, live", [
    ("state/handoffs/2026-12-01-b.md", "state/handoffs/2026-12/2026-12-01-b.md"),
    ("state/handoffs/2026-12/2026-12-01-b.md", "state/handoffs/2026-12-01-b.md"),
])
def test_reverse_joins_ignore_the_month_folder(tmp_path: Path, cite: str, live: str) -> None:
    _w(tmp_path, "docs/plans/a.md", f"---\nstatus: implemented\npredecessor_handoff: {cite}\n---\n")
    _w(tmp_path, "docs/plans/s.md",
       "---\nstatus: implemented\nsizing_object: state/sizings/2026-12-01-s.yaml\n---\n")
    _w(tmp_path, "state/sizings/2026-12/2026-12-01-s.yaml", f"baton: {cite}\n")
    out = _batons(tmp_path, **{live: {}})[live]
    assert {e["target_path"] for e in out} == {"docs/plans/a.md", "docs/plans/s.md"}
