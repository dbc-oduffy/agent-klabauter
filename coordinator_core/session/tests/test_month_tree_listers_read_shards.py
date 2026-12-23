"""Each lister of plans, handoffs and sizings reads flat and `<YYYY-MM>/` records, once each."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import completion_record_integrity as cri
from coordinator_core import pickup_brief
from coordinator_core.ops import cruft_sweep, handoff_match
from coordinator_core.ops.dispatch_emit import predecessor_state
from coordinator_core.plan_assemble.predicates import supersedes_index
from coordinator_core.session import output_tree_layout as otl
from coordinator_core.session import work_state
from coordinator_core.ops import (
    assert_plan_sizing_citation,
    backfill_reference_edges,
    cascade_divergence_report,
    changelog_ops,
    goal_kr_cascade,
    roadmap_dag,
)
from coordinator_core.ops import (
    baton_close_report_readers,
    baton_close_report_targets,
    baton_drift_sweep,
    deferral_detect_partial_strangle,
    dirty_tree_gate,
    draft_plan_aging,
    plan_match,
    roadmap_link_plan,
)
from coordinator_core.ops.ceremony import close_review
from coordinator_core.ops.dispatch_emit import plan_linked_handoffs
from coordinator_core.ops.fleet import archive_plans, memo_send
from coordinator_core.pickup_assemble import apply as pickup_apply
from coordinator_core.plan_assemble.predicates import composition_graph, concurrent_preflight
from coordinator_core.session import claims, session_facts
from coordinator_core.workday_start import day_envelope, manifest
from coordinator_core.write_guards import nudge_terminal_artifact_edit as nudge

MONTH = "2026-01"
FLAT = "2026-01-02-topic-flat"
SHARD = "2026-01-03-topic-shard"
STRAY = "2026-01-04-topic-stray"


def _seed(root: Path, tree: str, suffix: str, text) -> None:
    for folder, stem in (("", FLAT), (MONTH, SHARD), ("notes", STRAY)):
        path = root / tree / folder / f"{stem}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text(stem), encoding="utf-8")


def _plans(root: Path, extra: str = "") -> None:
    _seed(root, "docs/plans", ".md", lambda s: f"---\nplan_id: {s}\nstatus: draft\n{extra}---\nbody\n")


def _handoffs(root: Path, extra: str = "") -> None:
    _seed(
        root, "state/handoffs", ".md",
        lambda s: f"---\nhandoff_id: {s}\nstatus: open\n{extra}---\nbody\n",
    )


def _both(names) -> None:
    assert sorted(Path(n).stem for n in names) == [FLAT, SHARD]


def test_goal_kr_outstanding_plans(tmp_path):
    _plans(tmp_path, "prime_exit_criterion:\n  derived_from: g#kr-1\n")
    _both(goal_kr_cascade._outstanding_plans(tmp_path, ("g", "kr-1")))


def test_memo_parked_thread_gate_finds_either_form(tmp_path):
    row = (
        "```yaml plan-tasks\n- id: C1\n  external_gate:\n  - owner_repo: me\n"
        "    closure_key: {kind: memo-thread, id: thread-x.md}\n```\n"
    )
    for folder, stem in (("", FLAT), (MONTH, SHARD)):
        repo = tmp_path / stem
        path = repo / "docs/plans" / folder / f"{stem}.md"
        path.parent.mkdir(parents=True)
        path.write_text(row, encoding="utf-8")
        assert memo_send._parked_thread_gate(repo, "thread-x.md", {"me"}) == (f"{stem}.md", "C1")


def test_archive_plans_collects_and_keeps_destination(tmp_path):
    _plans(tmp_path)
    live = archive_plans.collect_live_plan_paths(tmp_path)
    _both(live)
    for plan in live:
        dest = archive_plans.plan_archive_dest(tmp_path, plan)
        assert dest == tmp_path / "archive" / "specs" / MONTH / plan.name


def test_cascade_divergence_plans_and_handoffs(tmp_path):
    _plans(tmp_path)
    _handoffs(tmp_path)
    _both(cascade_divergence_report._iter_plan_paths(tmp_path))
    _, by_path, count = cascade_divergence_report._collect_handoff_index(tmp_path)
    assert count == 2
    _both(by_path)


def test_close_review_plan_tips(tmp_path):
    sha = {FLAT: "a" * 40, SHARD: "b" * 40, STRAY: "c" * 40}
    _seed(
        tmp_path, "docs/plans", ".md",
        lambda s: f"---\ndeliverable_id: d1\nreview_stamp:\n  terminal_commit_sha: {sha[s]}\n---\n",
    )
    assert close_review._plan_tips(tmp_path, frozenset({"d1"}), "") == ["a" * 40, "b" * 40]


def test_assert_plan_sizing_citation(tmp_path):
    _plans(tmp_path, "sizing_object: state/sizings/none.yaml\n")
    dangling, _, _ = assert_plan_sizing_citation._scan_plans(str(tmp_path))
    _both(rel for rel, _cited in dangling)


def test_changelog_handoffs_for_date(tmp_path):
    for folder, name in (("", "2026-01-02-a"), (MONTH, "2026-01-02-b"), ("notes", "2026-01-02-c")):
        path = tmp_path / "state/handoffs" / folder / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    listed, paths = changelog_ops._handoffs_for_date(tmp_path, "2026-01-02")
    assert [p.stem for p in paths] == ["2026-01-02-a", "2026-01-02-b"]
    assert f"state/handoffs/{MONTH}/2026-01-02-b.md" in listed


def test_backfill_catalog_and_referrers(tmp_path):
    _plans(tmp_path)
    _handoffs(tmp_path)
    catalog = backfill_reference_edges._catalog_targets(tmp_path)
    assert sorted(catalog) == [FLAT, SHARD]
    referrers = backfill_reference_edges._live_referrers(tmp_path)
    assert sorted(p.stem for p in referrers) == [FLAT, FLAT, SHARD, SHARD]


def test_plan_linked_handoffs(tmp_path):
    target = tmp_path / "docs/plans" / MONTH / "2026-01-05-goal.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\nplan_id: pln-goal\nstatus: implemented\n---\n", encoding="utf-8")
    _handoffs(tmp_path, "plan_ids: [pln-goal]\n")
    _plans(tmp_path)
    index = plan_linked_handoffs._plan_id_index(tmp_path)
    assert {FLAT, SHARD, "pln-goal"} <= set(index) and STRAY not in index
    _both(plan_linked_handoffs.linked_handoffs(tmp_path, f"docs/plans/{MONTH}/2026-01-05-goal.md"))


def test_composition_and_completion_plan_listings(tmp_path):
    _plans(tmp_path)
    _both(composition_graph._live_plan_files(tmp_path))
    _both(cri.build_plan_index(tmp_path).values())
    for slug in (FLAT, SHARD):
        info = cri._governing_plan_status(tmp_path, {"chain": slug})
        assert info.resolved and info.plan_status == "draft"


def test_concurrent_preflight_both_legs(tmp_path, monkeypatch):
    _plans(tmp_path, "source_memo: memo.md\n")
    hits = concurrent_preflight._source_memo_collision(tmp_path, "memo.md", None)["frontmatter_hits"]
    _both(hits)

    class _Day(concurrent_preflight.datetime.date):
        @classmethod
        def today(cls):
            return cls(2026, 1, 3)

    monkeypatch.setattr(concurrent_preflight, "datetime", SimpleNamespace(date=_Day))
    monkeypatch.setattr(
        concurrent_preflight.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
    )
    out = concurrent_preflight._today_dated_plan_collision(tmp_path)
    assert out["today_dated_plan_files"] == [f"{SHARD}.md"]


def test_day_envelope_markdown_heads(tmp_path):
    _handoffs(tmp_path)
    _both(path for path, _ in day_envelope._markdown_heads(tmp_path / "state/handoffs"))


def test_roadmap_dag_and_claims_live_handoffs(tmp_path):
    _handoffs(tmp_path)
    paths, errors = roadmap_dag._collect_stub_paths(tmp_path)
    assert not errors
    _both(paths)
    paths, errors = claims._collect_live_handoff_paths(tmp_path)
    assert not errors
    _both(paths)


def test_pickup_baton_pointer_and_claimed_report(tmp_path):
    _handoffs(tmp_path)
    from coordinator_core import pickup_assemble

    for slug, found in ((FLAT, True), (SHARD, True), (STRAY, False)):
        assert pickup_assemble._confirmed_owned_pointer_resolves(slug, tmp_path) is found
    _seed(
        tmp_path, "state/handoffs", ".md",
        lambda s: "---\nstatus: claimed\nclaimed_by: nobody\n---\n",
    )
    code, report = pickup_apply.adjudicate_claimed_batons(tmp_path)
    assert code == pickup_apply.APPLY_EXIT_OK
    _both(row["path"] for row in report["rows"])
    assert f"state/handoffs/{MONTH}/{SHARD}.md" in [row["path"] for row in report["rows"]]


def test_session_facts_terminal_sizings(tmp_path):
    _seed(tmp_path, "state/sizings", ".yaml", lambda s: "status: shipped\n")
    fact = session_facts._session_terminal_sizings_impl(
        tmp_path, {"degraded": False, "value": {"paths": set()}}
    )
    _both(entry["path"] for entry in fact["value"]["terminal"])


def test_nudge_candidates_return_real_paths_newest_month_first(tmp_path):
    _handoffs(tmp_path)
    _seed(tmp_path, "state/sizings", ".yaml", lambda s: "status: sized\n")
    for found, tree, suffix in (
        (nudge._handoff_candidates(tmp_path, {"topic"}, limit=9), "state/handoffs", ".md"),
        (nudge._sizing_candidates(tmp_path, {"topic"}, limit=9), "state/sizings", ".yaml"),
    ):
        assert found == [f"{tree}/{MONTH}/{SHARD}{suffix}", f"{tree}/{FLAT}{suffix}"]


def test_dir_entries_read_flat_and_month_folders_only(tmp_path):
    _handoffs(tmp_path)
    (tmp_path / "state/handoffs/README.md").write_text("x", encoding="utf-8")
    _both(otl.iter_dir_entries(tmp_path / "state/handoffs", ".md"))
    assert otl.iter_dir_entries(tmp_path / "absent", ".md") == []
    with pytest.raises(OSError):
        otl.iter_dir_entries(tmp_path / "absent", ".md", strict=True)


def test_handoff_match_and_work_state_read_month_folders(tmp_path):
    _handoffs(tmp_path, "title: t\n")
    handoffs = tmp_path / "state/handoffs"
    _both(row["id"] for row in handoff_match._collect_handoffs(handoffs))
    _both(row["path"] for row in work_state._scan_handoff_dir(handoffs))


def test_predecessor_state_accepts_a_month_folder_baton_and_its_flat_cite(tmp_path):
    _handoffs(tmp_path)
    for cite in (f"state/handoffs/{MONTH}/{SHARD}.md", f"state/handoffs/{SHARD}.md"):
        plan = f"---\npredecessor_handoff: {cite}\n---\n"
        block = predecessor_state.resolve_predecessor_state(plan, tmp_path)
        assert f"state/handoffs/{MONTH}/{SHARD}.md" in block and "is not live" not in block
    stray = predecessor_state.resolve_predecessor_state(
        f"---\npredecessor_handoff: state/handoffs/notes/{STRAY}.md\n---\n", tmp_path
    )
    assert "is not live" in stray


def test_plan_id_lookup_and_supersedes_index_read_month_folders(tmp_path):
    _plans(tmp_path, "deliverable_id: dlv-x\nsuperseded_by: old\n")
    _both(pickup_brief._plans_with_frontmatter_id(tmp_path, "dlv-x"))
    _both(supersedes_index._build_reverse_index(tmp_path / "docs/plans")["old"])


def test_uuid_blocklist_protects_a_month_folder_baton(tmp_path):
    uuid = "12345678-1234-1234-1234-123456789abc"
    _handoffs(tmp_path, f"predecessor: {uuid}\n")
    assert cruft_sweep.build_uuid_blocklist(tmp_path / "state/handoffs") == ({uuid}, True)


def test_plan_ownership_and_dangling_references_read_month_folders(tmp_path):
    _handoffs(tmp_path, "deliverable_id: dlv-x\n")
    index = draft_plan_aging.build_handoff_owner_index(tmp_path)
    assert index == {"dlv-x": f"state/handoffs/{FLAT}.md"}
    found = draft_plan_aging._list_dangling_baton_plan_references(tmp_path, {})
    _both(row["handoff"] for row in found)
    assert f"state/handoffs/{MONTH}/{SHARD}.md" in [row["handoff"] for row in found]


def test_draft_aging_finds_a_month_folder_owner_and_scans_month_plans(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "state/handoffs" / MONTH / f"{SHARD}.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nstatus: open\n---\ndocs/plans/p.md\n", encoding="utf-8")
    assert draft_plan_aging._has_active_baton("docs/plans/p.md") == (True, None)
    assert draft_plan_aging._has_active_baton("docs/plans/other.md") == (False, None)
    _plans(tmp_path)
    seen = []
    monkeypatch.setattr(draft_plan_aging, "_load_completed_deliverable_ids", frozenset)
    monkeypatch.setattr(
        draft_plan_aging, "check_one", lambda f, *a, **k: (seen.append(f), (None, 0))[1]
    )
    draft_plan_aging.scan("docs/plans")
    _both(seen)


def test_strangle_planned_evidence_reads_month_plans(tmp_path):
    _seed(tmp_path, "docs/plans", ".md", lambda s: f"{s.rsplit('-', 1)[1]}-strangler verb\n")
    check = deferral_detect_partial_strangle._make_planned_check(tmp_path)
    assert check("verb", "shard-strangler") == f"docs/plans/{MONTH}/{SHARD}.md"
    assert check("verb", "stray-strangler") is None


def test_drift_sweep_and_close_report_count_month_batons(tmp_path):
    _handoffs(tmp_path)
    assert baton_drift_sweep.baton_drift_sweep(tmp_path)["total_live"] == 2
    headers, unreadable = baton_close_report_readers.read_baton_headers(str(tmp_path))
    _both([*headers, *unreadable])


def test_close_report_plan_index_and_cites_read_month_folders(tmp_path):
    _plans(tmp_path)
    reader = baton_close_report_targets._Reader(str(tmp_path))
    assert reader.plan_path_for_id(SHARD) == f"docs/plans/{MONTH}/{SHARD}.md"
    assert reader.plan_path_for_id(STRAY) is None
    for cite in (f"docs/plans/{SHARD}.md", f"docs/plans/{MONTH}/{SHARD}.md"):
        assert reader.status_of(cite, fenced=True) == (True, "draft")
    assert reader.status_of("docs/plans/absent.md", fenced=True) == (False, None)


def test_dirty_tree_scope_reads_month_batons(tmp_path, monkeypatch):
    _handoffs(tmp_path)
    seen = []
    monkeypatch.setattr(
        dirty_tree_gate, "resolve_claim_state",
        lambda path, **k: (seen.append(path), SimpleNamespace(holder=None))[1],
    )
    dirty_tree_gate._build_known_scope(str(tmp_path / "state/handoffs"), str(tmp_path))
    _both(seen)


def test_plan_match_reads_month_plans(tmp_path):
    _plans(tmp_path, "title: t\n")
    _both(row["id"] for row in plan_match._collect_plans(tmp_path / "docs/plans"))


def test_roadmap_link_finds_a_month_baton(tmp_path):
    _handoffs(tmp_path)
    path, _ = roadmap_link_plan._find_baton(tmp_path, SHARD)
    assert path == tmp_path / "state/handoffs" / MONTH / f"{SHARD}.md"
    assert roadmap_link_plan._find_baton(tmp_path, STRAY) is None


def test_workday_plan_count_counts_month_plans(tmp_path):
    _plans(tmp_path)
    assert manifest._plans_at_least(tmp_path, 2)
    assert not manifest._plans_at_least(tmp_path, 3)
