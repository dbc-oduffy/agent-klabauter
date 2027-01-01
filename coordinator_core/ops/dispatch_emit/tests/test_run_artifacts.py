"""run_artifacts: per-class candidate set read from a run's own record graph, zero git."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git import run as _git_run_module
from coordinator_core.ops.dispatch_emit import run_artifacts as ra

_REAL_RUN_GIT = _git_run_module.run_git

RUN = "ask-20261016T120000-bbbbbb"
OLD = "ask-20261016T100000-aaaaaa"
SIZING = "state/sizings/2026-10-16-x.yaml"
PLAN = "docs/plans/2026-10-16-x.md"
SLICE = "state/sizings/2026-10-16-x-slice-2.yaml"


@pytest.fixture(autouse=True)
def _no_git(monkeypatch):
    from coordinator_core.git import run as git_run

    armed = [True]

    def boom(*a, **k):
        # A module first imported while this guard is installed binds it by name for the rest of the
        # process; disarmed at teardown, the leaked binding delegates to the real runner.
        if armed[0]:
            raise AssertionError("run_artifacts must not spawn git")
        return _REAL_RUN_GIT(*a, **k)

    monkeypatch.setattr(git_run, "run_git", boom)
    yield
    armed[0] = False


def _w(root: Path, rel: str, text: str = "x\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def graph(tmp_path):
    root = tmp_path
    rec = f"state/warp/{RUN}"
    _w(root, f"{rec}/ask.md")
    _w(root, f"{rec}/halted.json", "{}")
    _w(root, f"{rec}/run.json", json.dumps({"sizing_rel": SIZING.replace("/", "\\")}))
    _w(root, f"{rec}/parent.json", json.dumps({"runs": [{"run_id": "s2", "slice_sizing": SLICE}]}))
    _w(root, SIZING, f"baton: state/handoffs/h.md  # c\nplan: '{PLAN}'\n")
    _w(root, "state/handoffs/h.md")
    _w(root, PLAN)
    _w(root, "docs/plans/2026-10-16-x.evidence.yaml")
    _w(root, "docs/plans/2026-10-16-x.seam.yaml")
    _w(root, f"docs/delivery/{RUN}.md")
    _w(root, SLICE)
    _w(root, "docs/reference/r.md")
    return root


def test_every_class_found(graph):
    a = ra.candidate_paths(graph, RUN, doc_paths=["docs/reference/r.md"])
    expect = {
        "record-dir": f"state/warp/{RUN}/halted.json",
        "sizing": SIZING,
        "baton": "state/handoffs/h.md",
        "plan": PLAN,
        "evidence-sidecar": "docs/plans/2026-10-16-x.evidence.yaml",
        "seam-sidecar": "docs/plans/2026-10-16-x.seam.yaml",
        "delivery-note": f"docs/delivery/{RUN}.md",
        "slice-sizing": SLICE,
        "docs-stage": "docs/reference/r.md",
    }
    for cls, path in expect.items():
        assert path in a.by_class[cls], cls
        assert a.class_of(path) == cls
    assert a.paths() == tuple(sorted(set(a.paths())))
    assert a.record_dirs == (f"state/warp/{RUN}",)


def test_only_the_cross_box_record_files_are_record_dir_candidates(graph):
    rec = f"state/warp/{RUN}"
    _w(graph, f"{rec}/kept.json")
    _w(graph, f"{rec}/briefs/a.md")
    _w(graph, f"{rec}/briefs/halted.json")
    _w(graph, f"{rec}/withheld-blobs/abc")
    a = ra.candidate_paths(graph, RUN)
    assert a.by_class["record-dir"] == tuple(f"{rec}/{n}" for n in ("ask.md", "halted.json", "kept.json", "run.json"))
    for local in ("parent.json", "briefs/a.md", "briefs/halted.json", "withheld-blobs/abc"):
        assert a.class_of(f"{rec}/{local}") is None


ASK = "ask-20261016T110000-dddddd"


def _halted_ask(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    _w(root, f"state/warp/{ASK}/briefs/x.md")
    _w(root, f"state/warp/{ASK}/kept.json", "{}")
    _w(root, f"state/warp/{ASK}/withheld-prints.json", "{}")
    # halted_ask_run_for reads the lookup index only; the marker writer is what populates it.
    halted_run._write(root / f"state/warp/{ASK}", {"status": "halted", "sizing_rel": SIZING})


def test_ask_dir_resolved_from_halted_ask_run(graph):
    _halted_ask(graph)
    a = ra.candidate_paths(graph, RUN)
    got = a.by_class["ask-dir"]
    assert got == (f"state/warp/{ASK}/halted.json", f"state/warp/{ASK}/kept.json")
    assert a.class_of(f"state/warp/{ASK}/kept.json") == "ask-dir"
    assert a.class_of(f"state/warp/{ASK}/briefs/x.md") is None
    assert a.class_of(f"state/warp/{ASK}/withheld-prints.json") is None
    assert a.notes == ()


def test_ask_dir_from_run_json_ask_field(graph):
    other = "ask-20261016T115900-abcdef"
    _w(graph, f"state/warp/{other}/briefs/y.md")
    _w(graph, f"state/warp/{other}/kept.json")
    _w(graph, f"state/warp/{RUN}/run.json", json.dumps({"sizing_rel": SIZING, "ask": other}))
    a = ra.candidate_paths(graph, RUN)
    assert a.by_class["ask-dir"] == (f"state/warp/{other}/kept.json",)


def test_no_ask_dir_resolved_is_reported_not_guessed(graph):
    a = ra.candidate_paths(graph, RUN)
    assert "ask-dir" not in a.by_class
    assert a.notes and a.notes[0].startswith("ask-dir:")


def test_superseded_record_carries_only_the_cross_box_files(graph):
    _w(graph, f"state/warp/{OLD}/run.json", json.dumps({"sizing_rel": SIZING}))
    _w(graph, f"state/warp/{OLD}/briefs/p.md")
    _w(graph, f"state/warp/{OLD}/halted.json")
    a = ra.candidate_paths(graph, RUN).with_superseded([OLD], "state/warp")
    assert a.by_class["superseded-record"] == (f"state/warp/{OLD}/halted.json", f"state/warp/{OLD}/run.json")
    got = ra.superseded_runs(graph, RUN, SIZING, [f"state/warp/{OLD}/briefs/p.md"])
    assert got == (OLD,)


def _four_slice_parent(root: Path, rec_run: str) -> list[str]:
    slices = [f"state/sizings/2026-10-16-x-slice-{n}.yaml" for n in range(1, 5)]
    rows = [{"run_id": f"ask-20261016T12000{n}-{n:06d}", "slice_sizing": s} for n, s in enumerate(slices, 1)]
    _w(root, f"state/warp/{rec_run}/parent.json", json.dumps({"runs": rows}))
    for s in slices:
        _w(root, s)
    return slices


def test_parent_json_yields_only_own_slice_sizing(tmp_path):
    slices = _four_slice_parent(tmp_path, "ask-20261016T120002-000002")
    a = ra.candidate_paths(tmp_path, "ask-20261016T120002-000002")
    assert a.by_class["slice-sizing"] == (slices[1],)


def test_parent_level_record_keeps_every_slice_sizing(tmp_path):
    slices = _four_slice_parent(tmp_path, RUN)
    a = ra.candidate_paths(tmp_path, RUN)
    assert a.by_class["slice-sizing"] == tuple(sorted(slices))


def test_missing_run_json_yields_empty(tmp_path):
    a = ra.candidate_paths(tmp_path, "ask-20261016T120000-cccccc")
    assert a.paths() == ()


def test_explicit_args_win(graph):
    _w(graph, "state/sizings/other.yaml", "plan: docs/plans/z.md\n")
    _w(graph, "docs/plans/z.md")
    a = ra.candidate_paths(graph, RUN, sizing_rel="state/sizings/other.yaml", plan_rel="docs/plans/z.md")
    assert a.by_class["sizing"] == ("state/sizings/other.yaml",)
    assert a.by_class["plan"] == ("docs/plans/z.md",)


def test_doc_paths_filtering(graph):
    for rel in ("scratch/a.md", "state/warp/x/y.md"):
        _w(graph, rel)
    drive_abs = "C" + ":/abs.md"  # abs-path-ok: rejection fixture, built so no drive literal is in source
    a = ra.candidate_paths(
        graph, RUN, doc_paths=["scratch/a.md", "../out.md", "state/warp/x/y.md", drive_abs, "/abs.md", "docs/reference/r.md"]
    )
    assert a.by_class["docs-stage"] == ("docs/reference/r.md",)


def test_superseded_detection(graph):
    _w(graph, f"state/warp/{OLD}/halted.json")
    for name, sizing in ((OLD, SIZING), ("ask-20261016T110000-dddddd", "state/sizings/else.yaml"),
                         ("ask-20261016T130000-eeeeee", SIZING), ("ask-20261016T090000-ffffff", SIZING)):
        _w(graph, f"state/warp/{name}/run.json", json.dumps({"sizing_rel": sizing}))
    changed = [f"state/warp/{n}/run.json" for n in (OLD, "ask-20261016T110000-dddddd",
               "ask-20261016T130000-eeeeee", "ask-20261016T090000-ffffff")] + [f"state/warp/{RUN}/ask.md"]
    got = ra.superseded_runs(graph, RUN, SIZING, changed, live_run_ids=["ask-20261016T090000-ffffff"])
    assert got == (OLD,)
    assert ra.superseded_runs(graph, RUN, None, changed) == ()
    a = ra.candidate_paths(graph, RUN).with_superseded(got, "state/warp")
    assert f"state/warp/{OLD}/halted.json" in a.by_class["superseded-record"]
    assert f"state/warp/{OLD}" in a.record_dirs


def test_landable_withholds_peer_held_and_unclaimed(graph, monkeypatch):
    from coordinator_core.session import scope

    a = ra.candidate_paths(graph, RUN, doc_paths=["docs/reference/r.md"])
    monkeypatch.setattr(scope, "contested_by_live_peers", lambda paths, sid, cwd=None: {PLAN: ["peer"]})
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: [])
    changed = list(a.paths())
    out = ra.landable(graph, a, changed, ["state/handoffs/h.md"], session_id="s1")
    assert out.withheld[PLAN] == "peer-held"
    assert out.withheld["docs/reference/r.md"] == "not-claimed"
    assert "state/handoffs/h.md" not in out.present
    assert SIZING in out.present

    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: ["docs/reference/r.md"])
    monkeypatch.setattr(scope, "contested_by_live_peers", lambda paths, sid, cwd=None: None)
    out = ra.landable(graph, a, changed, [], session_id="s1")
    assert out.contest_unknown and not out.withheld


def test_landable_names_ignored_candidates_and_prompts_without_landing_them(graph):
    a = ra.candidate_paths(graph, RUN)
    prompt = f"state/warp/{RUN}/prompts/review-1.md"
    _w(graph, prompt)
    out = ra.landable(graph, a, a.paths(), ["state/handoffs/h.md", prompt], session_id=None)
    assert out.ignored_excluded == tuple(sorted(["state/handoffs/h.md", prompt]))
    assert "state/handoffs/h.md" not in out.present
    assert SIZING in out.present


def test_landable_names_nothing_when_nothing_is_ignored(graph):
    a = ra.candidate_paths(graph, RUN)
    _w(graph, f"state/warp/{RUN}/prompts/review-1.md")
    assert ra.landable(graph, a, a.paths(), [], session_id=None).ignored_excluded == ()


def test_ignored_probe_adds_prompt_files_to_the_candidates(graph):
    a = ra.candidate_paths(graph, RUN)
    prompt = f"state/warp/{RUN}/prompts/sub/p.md"
    _w(graph, prompt)
    probe = ra.ignored_probe(graph, a)
    assert prompt in probe and set(a.paths()) <= set(probe)


def test_landable_splits_deletions(graph, monkeypatch):
    from coordinator_core.git import commit

    a = ra.candidate_paths(graph, RUN)
    (graph / SLICE).unlink()
    monkeypatch.setattr(commit, "partition_declared_deletions", lambda root, gone: (list(gone), []))
    out = ra.landable(graph, a, a.paths(), [], session_id=None)
    assert out.deleted == (SLICE,) and SLICE not in out.present


@pytest.fixture
def mapped(graph):
    _w(graph, SIZING, f"baton: state/handoffs/h.md\nplan: '{PLAN}'\n")
    _w(graph, PLAN, f"---\nsizing_object: {SIZING}\n---\n")
    _w(graph, "state/handoffs/2026-10-16-x.md", f"sizing_object: {SIZING}\n")
    return graph


@pytest.mark.parametrize("home", ["docs/plans", "docs/plans/2026-10"])
def test_handoff_branch_reads_the_flat_or_sharded_plan(tmp_path, home):
    _w(tmp_path, "state/handoffs/2026-10-16-x.md", "no object here\n")
    _w(tmp_path, f"{home}/2026-10-16-x.md", f"sizing_object: {SIZING}\n")
    assert ra._sizing_of_artifact(tmp_path, "state/handoffs/2026-10-16-x.md") == SIZING


def test_runs_of_artifacts_maps_each_class(mapped):
    paths = [PLAN, "docs/plans/2026-10-16-x.evidence.yaml", "docs/plans/2026-10-16-x.seam.yaml",
             "state/handoffs/2026-10-16-x.md", f"docs/delivery/{RUN}.md", SLICE, SIZING]
    got = ra.runs_of_artifacts(mapped, [p.replace("/", "\\") for p in paths])
    assert got == {p: RUN for p in paths}


def test_runs_of_artifacts_handoff_falls_back_to_plan(mapped):
    _w(mapped, "state/handoffs/2026-10-16-x.md", "no frontmatter\n")
    assert ra.runs_of_artifacts(mapped, ["state/handoffs/2026-10-16-x.md"]) == {
        "state/handoffs/2026-10-16-x.md": RUN
    }


def test_runs_of_artifacts_latest_stamp_wins(mapped):
    newer = "ask-20261016T130000-eeeeee"
    _w(mapped, f"state/warp/{newer}/run.json", json.dumps({"sizing_rel": SIZING}))
    _w(mapped, "state/warp/ask-20261016T090000-ffffff/run.json", json.dumps({"sizing_rel": SIZING}))
    assert ra.runs_of_artifacts(mapped, [PLAN]) == {PLAN: newer}


def test_runs_of_artifacts_unmapped_paths_absent(mapped):
    _w(mapped, "docs/plans/nosizing.md", "no key\n")
    _w(mapped, "docs/delivery/ask-20261016T150000-999999.md")
    _w(mapped, "state/sizings/unbound.yaml")
    _w(mapped, "docs/plans/orphan.md", "sizing_object: state/sizings/unbound.yaml\n")
    got = ra.runs_of_artifacts(
        mapped,
        ["docs/plans/nosizing.md", "docs/delivery/ask-20261016T150000-999999.md", "state/sizings/unbound.yaml",
         "docs/plans/orphan.md", f"state/warp/{RUN}/run.json", "src/a.py"],
    )
    assert got == {}


def test_runs_of_artifacts_no_reads_for_unrelated(mapped, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("read")

    monkeypatch.setattr(ra, "_read_text", boom)
    monkeypatch.setattr(ra, "_read_json", boom)
    assert ra.runs_of_artifacts(mapped, ["src/a.py", f"state/warp/{RUN}/ask.md"]) == {}


def test_runs_of_artifacts_round_trip_filter(mapped, monkeypatch):
    monkeypatch.setattr(
        ra, "candidate_paths",
        lambda root, rid, **k: ra.RunArtifacts(rid, {"plan": (PLAN,)}, (), root),
    )
    assert ra.runs_of_artifacts(mapped, [PLAN, SIZING]) == {PLAN: RUN}


def test_residue_empty_when_all_landed(graph):
    a = ra.candidate_paths(graph, RUN)
    assert ra.residue(a, a.paths(), a.paths(), {}) == {}
    left = ra.residue(a, [SIZING, "unrelated.py"], [], {})
    assert left == {SIZING: "sizing"}
    assert ra.residue(a, [SIZING], [], {SIZING: "peer-held"}) == {}


def test_residue_leaves_a_foreign_dirty_path_unclaimed(graph):
    a = ra.candidate_paths(graph, RUN)
    assert ra.residue(a, [SIZING], [], {}, foreign=[SIZING]) == {}
    assert ra.residue(a, [SIZING], [], {}, foreign=["other.py"]) == {SIZING: "sizing"}


def test_record_dir_walk_skips_emitted_workflow_scripts_and_receipts(tmp_path):
    from coordinator_core.ops.dispatch_emit.run_artifacts import _tree_files

    rd = tmp_path / "state" / "warp" / "r1"
    rd.mkdir(parents=True)
    for name in ("halted.json", "resume-script.workflow.mjs", "resume-script.workflow.mjs.emitted.json"):
        (rd / name).write_text("x", encoding="utf-8")
    assert _tree_files(tmp_path, "state/warp/r1") == ["state/warp/r1/halted.json"]


def test_record_dir_walk_includes_prompts_dir_and_siblings(tmp_path):
    from coordinator_core.ops.dispatch_emit.run_artifacts import _tree_files

    rd = tmp_path / "state" / "warp" / "r1"
    (rd / "prompts").mkdir(parents=True)
    (rd / "other").mkdir()
    (rd / "prompts" / "review-1.md").write_text("x", encoding="utf-8")
    (rd / "other" / "keep.md").write_text("x", encoding="utf-8")
    (rd / "halted.json").write_text("x", encoding="utf-8")
    assert _tree_files(tmp_path, "state/warp/r1") == [
        "state/warp/r1/halted.json",
        "state/warp/r1/other/keep.md",
        "state/warp/r1/prompts/review-1.md",
    ]


def test_candidate_paths_leaves_prompts_in_the_local_store(graph):
    prompt = f"state/warp/{RUN}/prompts/review-1.md"
    _w(graph, prompt)
    assert ra.candidate_paths(graph, RUN).class_of(prompt) is None
    assert ra.candidate_paths(graph, RUN).class_of(f"state/warp/{RUN}/halted.json") == "record-dir"


def test_write_tracked_outcome_round_trips_outside_run_state(tmp_path):
    run_id = "warp-x-20261102T000000-abcdef"
    rec = tmp_path / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "run.json").write_text('{"sizing_rel": "state/sizings/x.yaml"}', encoding="utf-8")
    rel = ra.write_tracked_outcome(tmp_path, run_id, "halted", halt_kind="abandoned")
    assert rel == f"state/run-evidence/2026-11/{run_id}/outcome.json"
    assert not ra.is_run_state(rel)
    got = ra.read_tracked_outcome(tmp_path, run_id)
    assert got["state"] == "halted" and got["sizing_rel"] == "state/sizings/x.yaml"


def test_tracked_outcome_is_rewritten_where_it_sits(tmp_path):
    run_id = "warp-x-20261102T000000-abcdef"
    flat = tmp_path / "state" / "run-evidence" / run_id / "outcome.json"
    flat.parent.mkdir(parents=True)
    flat.write_text('{"state": "halted"}', encoding="utf-8")
    assert ra.write_tracked_outcome(tmp_path, run_id, "closed") == f"state/run-evidence/{run_id}/outcome.json"
    assert not (tmp_path / "state" / "run-evidence" / "2026-11").exists()


def test_outcome_for_an_undated_run_id_stays_flat(tmp_path):
    assert ra.write_tracked_outcome(tmp_path, "x-run", "halted") == "state/run-evidence/x-run/outcome.json"


def test_outcome_joins_an_existing_flat_evidence_folder(tmp_path):
    run_id = "warp-x-20261102T000000-abcdef"
    folder = tmp_path / "state" / "run-evidence" / run_id
    folder.mkdir(parents=True)
    (folder / "evidence.md").write_text("x", encoding="utf-8")
    assert ra.write_tracked_outcome(tmp_path, run_id, "halted") == f"state/run-evidence/{run_id}/outcome.json"


def test_every_lister_returns_the_same_runs_flat_sharded_and_moved(tmp_path):
    from coordinator_core import baton_index
    from coordinator_core.distill.run_shell import gather_facts
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import abandoned_runs, backfill_run_records

    flat_id = "warp-a-20261102T000000-aaaaaa"
    sharded_id = "warp-b-20261102T000000-bbbbbb"
    moved_id = "undated-moved"
    homes = {
        flat_id: f"state/run-evidence/{flat_id}",
        sharded_id: f"state/run-evidence/2026-11/{sharded_id}",
        moved_id: f"state/run-evidence/2026-09/{moved_id}",
    }
    for run_id, home in homes.items():
        (tmp_path / home).mkdir(parents=True)
        (tmp_path / home / "outcome.json").write_text('{"state": "shipped"}', encoding="utf-8")
        halted = tmp_path / "state" / "warp" / run_id / "halted.json"
        halted.parent.mkdir(parents=True)
        halted.write_text('{"status": "closed"}', encoding="utf-8")
    (tmp_path / "state" / "run-evidence" / "REDIRECTS.md").write_text(
        f"| state/run-evidence/{moved_id} | {homes[moved_id]} |\n", encoding="utf-8"
    )
    expected = sorted(homes)

    assert [r for r, _ in baton_index.iter_run_evidence(tmp_path)] == expected
    assert sorted(baton_index.load(tmp_path).runs) == expected
    assert sorted(abandoned_runs._mislabeled_closed(tmp_path)) == expected
    assert backfill_run_records._run_names(tmp_path) == expected
    records = warp_run_deliverable._tracked_outcome_records(tmp_path, set())
    assert [r.run_id for r in records] == expected
    for run_id, home in homes.items():
        assert ra.outcome_locate(tmp_path, run_id) == f"{home}/outcome.json"
        assert ra.read_tracked_outcome(tmp_path, run_id)["state"] == "shipped"
        assert gather_facts(tmp_path, run_id, "none: test").outcome.startswith("shipped")


def test_mise_family_is_found_flat_and_in_a_month_folder(tmp_path):
    for rel in ("state/mise-inventory/2026-11-02-x.md", "state/mise-inventory/2026-11/2026-11-02-x-t1.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("inventory\n", encoding="utf-8")
    found = ra.mise_candidate_paths(tmp_path, "2026-11-02-x").by_class["mise-inventory"]
    assert set(found) == {"state/mise-inventory/2026-11-02-x.md", "state/mise-inventory/2026-11/2026-11-02-x-t1.md"}
    assert ra.write_tracked_outcome(tmp_path, "../evil", "landed") is None
    assert ra.read_tracked_outcome(tmp_path, "../evil") == {}


def test_write_tracked_outcome_is_lf_and_skips_an_unchanged_rewrite(tmp_path):
    run_id = "warp-x-20261102T000000-abcdef"
    rel = ra.write_tracked_outcome(tmp_path, run_id, "halted")
    target = tmp_path / rel
    assert b"\r" not in target.read_bytes() and target.read_bytes().endswith(b"}\n")
    ns = target.stat().st_mtime_ns
    assert ra.write_tracked_outcome(tmp_path, run_id, "halted") == rel
    assert target.stat().st_mtime_ns == ns
    assert ra.write_tracked_outcome(tmp_path, run_id, "landed") == rel
    assert ra.read_tracked_outcome(tmp_path, run_id)["state"] == "landed"
    assert b"\r" not in target.read_bytes()
    assert list(target.parent.glob("*.tmp")) == []


def _register_text(rows: list) -> str:
    import yaml

    return "schema: sizing-object\nstatus: routed\n" + yaml.safe_dump(
        {"requirement_register": {"sources": [{"doc": "b.md", "ref": "r@1"}], "rows": rows}}, sort_keys=False)


def _row(rid: str, status: str, **extra) -> dict:
    return {"id": rid, "source_text": rid, "surface": "ui", "status": status, "claimed_by": [], **extra}


def test_a_landed_outcome_is_partial_while_a_register_row_is_open_or_a_ledger_item_not_met(tmp_path):
    _w(tmp_path, SIZING, _register_text([_row("R1", "met", wired=True), _row("R2", "open"), _row("R3", "partial")]))
    _w(tmp_path, f"state/warp/{RUN}/run.json", json.dumps({"sizing_rel": SIZING}))
    verdict = {"items": [{"id": "R1", "status": "met"}, {"id": "R2", "status": "met"}, {"id": "R9", "status": "not_met"}]}

    ra.write_tracked_outcome(tmp_path, RUN, "landed", ledger_verdict=verdict)

    closure = ra.read_tracked_outcome(tmp_path, RUN)["closure"]
    assert closure["verdict"] == "partial"
    assert [r["id"] for r in closure["open_rows"]] == ["R2", "R3"]
    assert closure["not_met_items"] == ["R9"]
    assert closure["ledger_met_open_rows"] == ["R2"]
    assert closure["register"] == {"R1": "met", "R2": "open", "R3": "partial"}


def test_a_landed_outcome_is_finished_only_when_every_row_is_closed_and_no_item_not_met(tmp_path):
    ruling = {"source": "pm", "quote": "q", "ref": "r", "on": "2026-11-24"}
    _w(tmp_path, SIZING, _register_text([_row("R1", "met", wired=True), _row("R2", "deferred", ruling=ruling)]))
    _w(tmp_path, f"state/warp/{RUN}/run.json", json.dumps({"sizing_rel": SIZING}))

    ra.write_tracked_outcome(tmp_path, RUN, "landed", ledger_verdict={"items": [{"id": "R1", "status": "met"}]})

    closure = ra.read_tracked_outcome(tmp_path, RUN)["closure"]
    assert (closure["verdict"], closure["open_rows"], closure["not_met_items"]) == ("finished", [], [])


def test_a_landed_outcome_over_an_unreadable_sizing_is_not_finished(tmp_path):
    _w(tmp_path, f"state/warp/{RUN}/run.json", json.dumps({"sizing_rel": SIZING}))

    ra.write_tracked_outcome(tmp_path, RUN, "landed")

    assert ra.read_tracked_outcome(tmp_path, RUN)["closure"]["verdict"] == "partial"


def test_a_non_landed_outcome_carries_no_closure(tmp_path):
    _w(tmp_path, SIZING, _register_text([_row("R1", "open")]))
    _w(tmp_path, f"state/warp/{RUN}/run.json", json.dumps({"sizing_rel": SIZING}))

    ra.write_tracked_outcome(tmp_path, RUN, "halted")

    assert "closure" not in ra.read_tracked_outcome(tmp_path, RUN)


def test_sharded_delivery_note_is_a_candidate_and_maps_back(graph):
    shard = f"docs/delivery/2026-10/{RUN}.md"
    (graph / f"docs/delivery/{RUN}.md").unlink()
    assert "delivery-note" not in ra.candidate_paths(graph, RUN).by_class
    _w(graph, shard)
    assert ra.candidate_paths(graph, RUN).by_class["delivery-note"] == (shard,)
    assert ra.runs_of_artifacts(graph, [shard]) == {shard: RUN}


def test_flat_delivery_note_still_maps_back(graph):
    flat = f"docs/delivery/{RUN}.md"
    assert ra.runs_of_artifacts(graph, [flat]) == {flat: RUN}
