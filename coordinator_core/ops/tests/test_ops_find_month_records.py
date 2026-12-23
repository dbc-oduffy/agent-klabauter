"""dag and op readers find a handoff, plan or sizing whether it is flat or in a `<YYYY-MM>/` folder."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import dag
from coordinator_core.ops import handoff_lineage_ancestry, handoff_stamp, plan_backfill_warp_executing
from coordinator_core.ops.dispatch_emit import extant_work
from coordinator_core.ops.fleet import terminal_sizing_drain

SLUG = "2026-01-03-topic"
FOLDERS = pytest.mark.parametrize("month", ["", "2026-01/"], ids=["flat", "month"])


def _write(path: Path, text: str = "---\nstatus: open\n---\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@FOLDERS
def test_dag_corpus_lists_live_handoffs_and_not_the_archive_folder(tmp_path, month):
    live = _write(tmp_path / f"state/handoffs/{month}{SLUG}.md")
    _write(tmp_path / "state/handoffs/.archive/2026-01-01-gone.md")
    paths = dag.scan_repo_handoff_corpus(str(tmp_path))
    assert paths == [str(live)]


@FOLDERS
def test_pre_executing_plans_return_the_real_path(tmp_path, month):
    _write(tmp_path / f"docs/plans/{month}{SLUG}.md", "---\nplan_id: pln-x\nstatus: executing\n---\n")
    found = plan_backfill_warp_executing._pre_executing_plans(tmp_path, {"pln-x": []})
    assert found == [(f"docs/plans/{month}{SLUG}.md", "pln-x", "executing")]


@FOLDERS
def test_continued_into_accepts_a_bare_name_and_a_flat_cite(tmp_path, month):
    _write(tmp_path / f"state/handoffs/{month}{SLUG}.md")
    for value in (f"{SLUG}.md", f"state/handoffs/{SLUG}.md"):
        assert handoff_stamp._resolve_continued_into(tmp_path, value), value
    assert not handoff_stamp._resolve_continued_into(tmp_path, "state/handoffs/2026-01-04-absent.md")


@FOLDERS
def test_lineage_start_by_id_and_by_flat_path(tmp_path, month):
    baton = _write(tmp_path / f"state/handoffs/{month}{SLUG}.md")
    for params in ({"handoff_id": SLUG}, {"path": f"state/handoffs/{SLUG}.md"}):
        assert handoff_lineage_ancestry._resolve_start_path(params, tmp_path) == baton, params
    assert handoff_lineage_ancestry._resolve_start_path({"handoff_id": "absent"}, tmp_path) is None


@FOLDERS
def test_plan_resolver_finds_the_live_plan_before_the_archive(tmp_path, month):
    plan = _write(tmp_path / f"docs/plans/{month}{SLUG}.md")
    _write(tmp_path / f"archive/specs/2026-01/{SLUG}.md")
    resolver = terminal_sizing_drain.PlanResolver(tmp_path)
    assert resolver.resolve(f"docs/plans/{SLUG}.md") == plan


@FOLDERS
def test_extant_sizing_by_slug_and_never_the_routed_one(tmp_path, monkeypatch, month):
    _write(tmp_path / f"state/sizings/{month}{SLUG}.yaml", "name: n\nintent: do the thing\n")
    monkeypatch.setattr(extant_work, "_classify", lambda kind, rel, *a, **k: (kind, rel))

    def hits(sizing_rel: str) -> list:
        found = extant_work._candidates(str(tmp_path), SLUG, "", frozenset(), sizing_rel, ())
        return [hit for hit in found if hit[0] == "sizing"]

    assert hits("") == [("sizing", f"state/sizings/{month}{SLUG}.yaml")]
    for own in (f"state/sizings/{SLUG}.yaml", f"state/sizings/{month}{SLUG}.yaml"):
        assert hits(own) == [], own


@FOLDERS
def test_extant_plan_and_baton_edges_accept_a_flat_cite(tmp_path, monkeypatch, month):
    name = "2026-01-04-edge"
    _write(tmp_path / f"docs/plans/{month}{name}.md", "---\ntitle: t\nstatus: executing\n---\n")
    _write(tmp_path / f"state/handoffs/{month}{name}.md", "---\ntitle: t\nstatus: open\n---\n")
    sizing = "state/sizings/2026-01-05-routed.yaml"
    _write(tmp_path / sizing, f"plan: docs/plans/{name}.md\nbaton: state/handoffs/{name}.md\n")
    monkeypatch.setattr(extant_work, "_classify", lambda kind, rel, *a, **k: (kind, rel))

    found = list(extant_work._candidates(str(tmp_path), "", "", frozenset(), sizing, ()))
    assert ("plan", f"docs/plans/{month}{name}.md") in found
    assert ("handoff", f"state/handoffs/{month}{name}.md") in found
