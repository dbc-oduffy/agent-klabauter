"""roadmap.blitz_stage: stubs scaffolded and numbered from the roadmap's own
cluster edges, size reported against the M/L band, audit surfaced, gate report
frozen in plan-blitz's input shape, and a rerun that duplicates nothing."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

from coordinator_core.roadmap import blitz_stage as bs

pytestmark = pytest.mark.complete

CLUSTERS = """# Clusters — rm-test

> Stub slug prefix: `rmt`.

## C1 — Transport
**Rows:** A. **loe:** M
**blocked_by:** none inside the roadmap. **blocks:** C2.

## C2 — Outlets
**Rows:** B. **loe:** L
**blocked_by:** C1. **blocks:** C3.

## C3 — The ban
**Rows:** C. **loe:** M
**blocked_by:** C2.

## C4 — Side
**Rows:** D. **loe:** M
**blocked_by:** none.
"""

CLUSTERS_WITH_XS = CLUSTERS.replace("D. **loe:** M", "D. **loe:** XS")

RECON = """| Cluster | Verdict |
|---|---|
| C1 | **KEEP** |
| C2 | **KEEP** |
| C3 | **KEEP** |
| C4 | **KEEP** |
"""


@pytest.fixture(autouse=True)
def commit_calls(monkeypatch):
    calls = []

    def fake(repo_root, paths, message):
        calls.append({"paths": list(paths), "message": message})
        return {"committed": True, "sha": f"sha{len(calls)}"}

    monkeypatch.setattr(bs, "_commit_paths", fake)
    return calls


@pytest.fixture(autouse=True)
def gate_calls(monkeypatch):
    from coordinator_core.roadmap import gate_v2

    calls = []

    def fake(root, **kwargs):
        calls.append({"root": root, **kwargs})
        return {
            "batons": [{
                "id": "b1", "path": "state/handoffs/b1.md", "title": "t", "sized": True,
                "plan": {"path": "docs/plans/p.md"}, "execution_gate": {"open": True, "blocking": []},
                "sizing_objects": [],
            }],
            "waves": [["b1"]],
        }

    monkeypatch.setattr(gate_v2, "compute_gate_report", fake)
    return calls


def _make_roadmap(tmp_path: Path, roadmap_id: str, clusters: str) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    run = tmp_path / "state" / "roadmap" / roadmap_id
    run.mkdir(parents=True)
    (run / "clusters.md").write_text(clusters, encoding="utf-8")
    (run / "reconciliation.md").write_text(RECON, encoding="utf-8")
    (run / "OVERVIEW.md").write_text(f"---\nroadmap_id: {roadmap_id}\n---\n# o\n", encoding="utf-8")
    return run


@pytest.fixture
def roadmap(tmp_path: Path) -> Path:
    return _make_roadmap(tmp_path, "rm-test", CLUSTERS)


def _fm(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---")[1]


def _new_report_rel(roadmap_id: str = "rm-test") -> str:
    return f"state/plan-blitz/{datetime.now():%Y-%m}/{roadmap_id}/wave-1.gate-report.json"


def test_a_dated_roadmap_id_shards_a_new_trail_by_its_date(tmp_path):
    rel = bs._gate_report_rel(tmp_path, "2026-01-05-rm")
    assert rel == "state/plan-blitz/2026-01/2026-01-05-rm/wave-1.gate-report.json"


@pytest.mark.parametrize("trail", ["state/plan-blitz/rm-test", "state/plan-blitz/2026-01/rm-test", "moved"])
def test_an_existing_trail_is_read_where_it_sits(tmp_path, trail):
    if trail == "moved":
        trail = "state/plan-blitz/elsewhere/rm-test"
        home = tmp_path / "state" / "plan-blitz"
        home.mkdir(parents=True)
        (home / "REDIRECTS.md").write_text(
            f"| old | new |\n|---|---|\n| state/plan-blitz/rm-test | {trail} |\n", encoding="utf-8"
        )
    report = tmp_path / trail / bs.GATE_REPORT_NAME
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"batons": [], "waves": []}), encoding="utf-8")
    disk = bs.staged_from_disk(tmp_path, "rm-test", TRAIL)
    assert disk["gate_report_path"] == f"{trail}/{bs.GATE_REPORT_NAME}"


@pytest.mark.parametrize("parent", ["", "2026-01"])
def test_recycle_check_reads_flat_and_month_trails(tmp_path, parent, monkeypatch):
    bin_dir = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
    monkeypatch.syspath_prepend(str(bin_dir))  # a script launch puts its own dir on the path
    monkeypatch.delitem(sys.modules, "lib", raising=False)  # coordinator/lib shares the name
    spec = importlib.util.spec_from_file_location(
        "recycle_check_month_under_test",
        bin_dir / "recycle-check.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = tmp_path / "state" / "plan-blitz" / parent / "20260105T000000Z"
    run.mkdir(parents=True)
    assert module._trail_dirs(tmp_path / "state" / "plan-blitz") == [run]


def test_stubs_scaffolded_and_numbered_from_cluster_edges(tmp_path, roadmap):
    reply = bs.stage_roadmap(tmp_path, str(roadmap / "OVERVIEW.md"))
    assert reply["edge_source"] == "clusters.md"
    by_cluster = {s["cluster"]: s for s in reply["stubs"]}
    assert [by_cluster[c]["stub_id"] for c in ("C1", "C2", "C3")] == ["rmt-01", "rmt-02", "rmt-03"]
    assert by_cluster["C2"]["blocked_by"] == [by_cluster["C1"]["stub_id"]]
    fm = _fm(tmp_path / by_cluster["C2"]["path"])
    assert "kind: roadmap-baton" in fm and 'roadmap_id: "rm-test"' in fm
    assert f"  - \"{by_cluster['C1']['stub_id']}\"" in fm or f"  - {by_cluster['C1']['stub_id']}" in fm
    assert "covers:\n  - \"C2\"" in fm
    assert "loe: L" in fm
    assert 'deliverable_id: "dlv-' + by_cluster["C2"]["stub_id"] + '-' in fm
    assert reply["numbering"]["C3"]["wave"] > reply["numbering"]["C2"]["wave"] > reply["numbering"]["C1"]["wave"]


NO_PREFIX = CLUSTERS.replace("> Stub slug prefix: `rmt`.\n", "")


def test_date_led_roadmap_id_without_prefix_line_stages_with_derived_prefix(tmp_path):
    run = _make_roadmap(tmp_path, "2026-10-06-alpha", NO_PREFIX)
    reply = bs.stage_roadmap(tmp_path, str(run / "OVERVIEW.md"))
    ids = {s["stub_id"] for s in reply["stubs"]}
    assert ids and all(re.fullmatch(r"[a-z]+-[0-9]+", i) for i in ids)
    assert all(i.startswith("alpha-") for i in ids)


def test_derived_prefix_taken_by_another_roadmap_refuses(tmp_path):
    first = _make_roadmap(tmp_path, "2026-10-06-alpha", NO_PREFIX)
    bs.stage_roadmap(tmp_path, str(first / "OVERVIEW.md"))
    second = _make_roadmap(tmp_path, "2026-11-01-alpha", NO_PREFIX)
    with pytest.raises(bs.BlitzStageRefused, match="Stub slug prefix"):
        bs.stage_roadmap(tmp_path, str(second / "OVERVIEW.md"))


def test_derived_prefix_taken_by_longer_id_roadmap_refuses(tmp_path):
    first = _make_roadmap(tmp_path, "2026-10-06-alpha-two", NO_PREFIX)
    bs.stage_roadmap(tmp_path, str(first / "OVERVIEW.md"))
    second = _make_roadmap(tmp_path, "2026-10-06-alpha", NO_PREFIX)
    with pytest.raises(bs.BlitzStageRefused, match="Stub slug prefix"):
        bs.stage_roadmap(tmp_path, str(second / "OVERVIEW.md"))


def test_all_date_roadmap_id_without_prefix_line_is_refused(tmp_path):
    run = _make_roadmap(tmp_path, "2026-10-06", NO_PREFIX)
    with pytest.raises(bs.BlitzStageRefused, match="date-led"):
        bs.stage_roadmap(tmp_path, str(run / "OVERVIEW.md"))
    assert not (tmp_path / "state" / "handoffs").exists()


def test_derive_prefix_uses_initials_when_first_token_has_no_letters():
    assert bs._derive_date_led_prefix("2026-10-06-9-foo-bar") == "fb"
    assert bs._derive_date_led_prefix("2026-10-06-alpha-beta") == "alpha"


def test_date_led_roadmap_id_with_prefix_line_stages(tmp_path):
    run = _make_roadmap(tmp_path, "2026-10-06-alpha", CLUSTERS)
    reply = bs.stage_roadmap(tmp_path, str(run / "OVERVIEW.md"))
    assert {s["stub_id"] for s in reply["stubs"]} >= {"rmt-01"}


def test_edges_path_overrides_cluster_edges(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(CLUSTERS_WITH_XS, encoding="utf-8")
    edges = tmp_path / "edges.txt"
    edges.write_text("C1\nC2\nC3\nC4\nC1 <- C4\n", encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(roadmap), edges_path=str(edges))
    assert reply["edge_source"] == "edges_path"
    by_cluster = {s["cluster"]: s for s in reply["stubs"]}
    assert by_cluster["C1"]["covers"] == ["C4", "C1"]
    assert by_cluster["C1"]["blocked_by"] == []
    assert by_cluster["C2"]["blocked_by"] == []


def test_edge_free_small_cluster_is_flagged_unfoldable(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(CLUSTERS_WITH_XS, encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    ids = {s["cluster"]: s["stub_id"] for s in reply["stubs"]}
    folds = reply["folds"]
    assert set(folds["in_band"]) == {ids["C1"], ids["C2"], ids["C3"]}
    assert folds["merged"] == [] and folds["split"] == []
    assert folds["flagged"] == [
        {"stub_id": ids["C4"], "cluster": "C4", "reason": "unfoldable-small: no edge"}
    ]
    assert folds["routes"][ids["C1"]] == "plan"
    assert "ambiguities" not in folds and "unsized" not in folds


def test_every_cluster_missing_loe_is_named_in_one_refusal(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(
        "## C1 — a\n**loe:** M\n\n## C2 — b\n\n## C3 — c\n**blocked_by:** C1.\n", encoding="utf-8"
    )
    with pytest.raises(bs.BlitzStageRefused) as exc:
        bs.stage_roadmap(tmp_path, str(roadmap))
    assert str(exc.value).endswith("C2, C3")
    assert not (tmp_path / "state" / "handoffs").exists()


def _write_clusters(roadmap, body):
    (roadmap / "clusters.md").write_text(body, encoding="utf-8")
    (roadmap / "reconciliation.md").unlink()


def test_small_folds_into_its_sole_dependent_until_it_reaches_m(tmp_path, roadmap):
    _write_clusters(roadmap, """## C1 — a
**loe:** XS
**blocks:** C2.

## C2 — b
**loe:** S
**blocked_by:** C1. **blocks:** C3.

## C3 — c
**loe:** M
**blocked_by:** C2.
""")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert len(reply["stubs"]) == 1
    (stub,) = reply["stubs"]
    assert stub["covers"] == ["C1", "C2", "C3"] and stub["loe"] == "M"
    assert reply["folds"]["merged"] == [{"stub_id": stub["stub_id"], "sources": ["C1", "C2", "C3"], "loe": "M"}]
    assert "covers:\n  - \"C1\"\n  - \"C2\"\n  - \"C3\"" in _fm(tmp_path / stub["path"])
    assert reply["folds"]["flagged"] == []


def test_small_stops_folding_once_weight_reaches_m(tmp_path, roadmap):
    _write_clusters(roadmap, """## C1 — a
**loe:** S
**blocks:** C2.

## C2 — b
**loe:** S
**blocked_by:** C1. **blocks:** C3.

## C3 — c
**loe:** L
**blocked_by:** C2.
""")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert [s["covers"] for s in reply["stubs"]] == [["C1", "C2"], ["C3"]]
    assert [s["loe"] for s in reply["stubs"]] == ["M", "L"]


SEVERAL_DEPENDENTS = """## C1 — a
**loe:** XS
**blocks:** C2, C3.

## C2 — b
**loe:** M
**blocked_by:** C1.

## C3 — c
**loe:** M
**blocked_by:** C1.
"""


def test_tie_break_folds_into_earliest_candidate_and_records_the_key(tmp_path, roadmap):
    _write_clusters(roadmap, SEVERAL_DEPENDENTS)
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert len(reply["stubs"]) == 2 and reply["folds"]["flagged"] == []
    (tie,) = reply["folds"]["tie_breaks"]
    assert (tie["absorbed"], tie["into"], tie["candidates"]) == ("C1", "C2", ["C2", "C3"])
    assert tie["key"] == bs.TIE_BREAK_KEY
    assert {s["cluster"]: s["covers"] for s in reply["stubs"]}["C2"] == ["C1", "C2"]


def test_tie_break_is_deterministic(tmp_path):
    order = ["C1", "C2", "C3"]
    edges = [{"from": "C2", "to": "C1"}, {"from": "C3", "to": "C1"}]
    runs = [
        bs.fold_units(order, {"C1": "XS", "C2": "M", "C3": "M"}, edges, tie_break=True)
        for _ in range(3)
    ]
    assert all(r["tie_breaks"] == runs[0]["tie_breaks"] for r in runs)
    assert runs[0]["tie_breaks"][0]["into"] == "C2"


def test_without_tie_break_several_candidates_stay_flagged():
    edges = [{"from": "C2", "to": "C1"}, {"from": "C3", "to": "C1"}]
    fold = bs.fold_units(["C1", "C2", "C3"], {"C1": "XS", "C2": "M", "C3": "M"}, edges)
    assert fold["flagged"] == [{"cluster": "C1", "reason": "unfoldable-small: several candidates"}]
    assert fold["tie_breaks"] == []


def test_resume_does_not_refold_with_the_tie_break(tmp_path, roadmap):
    _write_clusters(roadmap, SEVERAL_DEPENDENTS)
    handoffs = tmp_path / "state" / "handoffs"
    bs_fold = bs.fold_units
    try:
        bs.fold_units = lambda *a, **k: bs_fold(*a, **{**k, "tie_break": False})
        legacy = bs.stage_roadmap(tmp_path, str(roadmap))
    finally:
        bs.fold_units = bs_fold
    assert len(legacy["stubs"]) == 3
    before = sorted((p.name, p.read_bytes()) for p in handoffs.rglob("*.md"))
    again = bs.stage_roadmap(tmp_path, str(roadmap))
    assert len(again["stubs"]) == 3 and all(s["created"] is False for s in again["stubs"])
    assert again["folds"]["tie_breaks"] == []
    assert sorted((p.name, p.read_bytes()) for p in handoffs.rglob("*.md")) == before


def test_merge_that_would_reach_xl_is_refused(tmp_path, roadmap):
    _write_clusters(roadmap, """## C1 — a
**loe:** S
**blocks:** C2.

## C2 — b
**loe:** XL
**blocked_by:** C1.
""")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    reasons = {f["cluster"]: f["reason"] for f in reply["folds"]["flagged"]}
    assert reasons["C1"] == "unfoldable-small: merge would reach XL" and reasons["C2"] == "xl-review"
    assert len(reply["stubs"]) == 2


def test_xxl_is_flagged_mis_made_and_never_split(tmp_path, roadmap):
    _write_clusters(roadmap, "## C1 — a\n**loe:** XXL\n")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["folds"]["flagged"][0]["reason"] == "mis-made: XXL"
    assert reply["folds"]["split"] == [] and len(reply["stubs"]) == 1


def test_small_with_no_dependent_folds_into_its_sole_dependency(tmp_path, roadmap):
    _write_clusters(roadmap, """## C1 — a
**loe:** L
**blocks:** C2.

## C2 — b
**loe:** XS
**blocked_by:** C1.
""")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    (stub,) = reply["stubs"]
    assert stub["covers"] == ["C1", "C2"] and stub["loe"] == "L"
    assert reply["folds"]["merged"][0]["sources"] == ["C1", "C2"]


def test_a_dependent_is_preferred_over_a_dependency(tmp_path, roadmap):
    _write_clusters(roadmap, """## C1 — a
**loe:** M
**blocks:** C2.

## C2 — b
**loe:** XS
**blocked_by:** C1. **blocks:** C3.

## C3 — c
**loe:** M
**blocked_by:** C2.
""")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert [s["covers"] for s in reply["stubs"]] == [["C1"], ["C2", "C3"]]


def test_edge_free_stubs_share_a_wave_and_the_dependent_is_later(tmp_path, roadmap):
    (roadmap / "reconciliation.md").write_text(
        "| Cluster | Verdict |\n|---|---|\n| C1 | **KEEP** |\n| C2 | **KEEP** |\n| C3 | **KEEP** |\n",
        encoding="utf-8",
    )
    (roadmap / "clusters.md").write_text("""## C1 — a
**loe:** M

## C2 — b
**loe:** M

## C3 — c
**loe:** L
**blocked_by:** C1.
""", encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    wave = {s["cluster"]: s["wave"] for s in reply["stubs"]}
    assert wave["C1"] == wave["C2"] == 1 and wave["C3"] == 2
    assert len(reply["stubs"]) == 3


def test_unknown_size_is_refused(tmp_path, roadmap):
    from coordinator_core.roadmap.blitz_stage import fold_units

    with pytest.raises(bs.BlitzStageRefused, match="expected one of"):
        fold_units(["C1"], {"C1": "HUGE"}, [])


def test_audit_result_is_surfaced(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(CLUSTERS_WITH_XS, encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    audit = reply["audit"]
    assert set(audit) == {"exit_code", "passed", "stdout", "stderr"}
    assert any("Stub-coverage: all 4 KEEP cluster(s) named exactly once" in line for line in audit["stdout"])
    assert audit["passed"] is True and audit["stderr"] == []


def test_unfoldable_small_stub_is_exempt_from_audit7_and_named(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(CLUSTERS_WITH_XS, encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    c4 = {s["cluster"]: s["stub_id"] for s in reply["stubs"]}["C4"]
    assert reply["unfoldable_small"] == [c4]
    assert any("Audit 7" in line and "unfoldable_small" in line and c4 in line for line in reply["audit"]["stdout"])
    (baton,) = (tmp_path / "state" / "handoffs").glob(f"????-??/*roadmap-{c4}.md")
    assert "fold_flag: unfoldable-small" in baton.read_text(encoding="utf-8")


def test_unflagged_small_stub_still_fails_audit7(tmp_path, roadmap):
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["audit"]["passed"] is True
    victim = next(s for s in reply["stubs"] if s["cluster"] == "C3")
    path = tmp_path / victim["path"]
    path.write_text(path.read_text(encoding="utf-8").replace("loe: M", "loe: S"), encoding="utf-8")
    again = bs.stage_roadmap(tmp_path, str(roadmap))
    assert again["audit"]["passed"] is False
    assert any("Audit 7" in line and victim["stub_id"] in line for line in again["audit"]["stderr"])


def test_staging_freezes_the_computed_gate_report(tmp_path, roadmap, gate_calls):
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    rel = _new_report_rel()
    assert reply["gate_report_state"] == "frozen-now"
    assert reply["gate_report_path"] == rel
    assert gate_calls == [{"root": tmp_path, "roadmap_id": "rm-test"}]
    frozen = json.loads((tmp_path / rel).read_text(encoding="utf-8"))
    assert frozen["waves"] == [["b1"]]
    (wave,) = reply["waves"]
    (baton,) = wave["batons"]
    assert baton["id"] == "b1" and baton["planPath"] == "docs/plans/p.md" and baton["executionOpen"] is True
    assert len(reply["stubs"]) == 4


def test_a_gate_read_refusal_is_the_staging_refusal_with_its_own_text(tmp_path, roadmap, monkeypatch):
    from coordinator_core.roadmap import gate_v2

    def refuse(*a, **k):
        raise gate_v2.GateReadRefused("handoff dir unreadable")

    monkeypatch.setattr(gate_v2, "compute_gate_report", refuse)
    with pytest.raises(bs.BlitzStageRefused, match="handoff dir unreadable"):
        bs.stage_roadmap(tmp_path, str(roadmap))
    assert not (tmp_path / "state" / "plan-blitz").exists()


def test_an_already_frozen_report_skips_the_compute(tmp_path, roadmap, gate_calls):
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    assert first["gate_report_state"] == "frozen-now"
    second = bs.stage_roadmap(tmp_path, str(roadmap))
    assert second["gate_report_state"] == "already-frozen"
    assert second["gate_report_path"] == first["gate_report_path"]
    assert second["waves"] == first["waves"]
    assert len(gate_calls) == 1


def test_a_legacy_frozen_report_is_not_reused_by_a_mutating_stage(tmp_path, roadmap, gate_calls):
    _freeze(tmp_path, {"batons": [], "waves": []})
    with pytest.raises(bs.BlitzStageRefused, match="stale frozen gate"):
        bs.stage_roadmap(tmp_path, str(roadmap))
    assert gate_calls == []
    assert not (tmp_path / "state" / "handoffs").exists()


def _freeze(tmp_path, report):
    frozen = tmp_path / "state" / "plan-blitz" / "rm-test" / "wave-1.gate-report.json"
    frozen.parent.mkdir(parents=True)
    frozen.write_text(json.dumps(report), encoding="utf-8")
    return frozen.relative_to(tmp_path).as_posix()


def test_op_reads_the_waves_of_an_already_frozen_report_without_staging(tmp_path):
    from coordinator_core.ops.roadmap_blitz_stage import _handler

    rel = _freeze(tmp_path, {"batons": [{"id": "b1", "path": "p1"}, {"id": "b2", "path": "p2"}], "waves": [["b1"], ["b2"]]})
    reply = _handler({"read_gate_report": rel}, repo_root=tmp_path / ".git")
    assert reply["gate_report_state"] == "already-frozen" and reply["gate_report_path"] == rel
    assert [[b["id"] for b in w["batons"]] for w in reply["waves"]] == [["b1"], ["b2"]]
    assert not (tmp_path / "state" / "handoffs").exists()


def test_op_read_of_a_gate_report_refuses_a_missing_or_foreign_path(tmp_path):
    from coordinator_core.ops.roadmap_blitz_stage import _handler

    for bad in ("state/plan-blitz/none/wave-1.gate-report.json", "../x/wave-1.gate-report.json", "state/other.json"):
        with pytest.raises(ValueError):
            _handler({"read_gate_report": bad}, repo_root=tmp_path / ".git")


def test_staged_from_disk_returns_gate_report_and_approval_a_truncated_reply_lost(tmp_path, roadmap, commit_calls):
    staged = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    truncated = {k: v for k, v in staged.items() if k not in ("gate_report_path", "approval_record")}
    assert "gate_report_path" not in truncated and "approval_record" not in truncated
    disk = bs.staged_from_disk(tmp_path, roadmap.name, TRAIL)
    assert disk["gate_report_path"] == staged["gate_report_path"]
    assert disk["approval_record"] == staged["approval_record"]
    assert disk["gate_report_state"] == "already-frozen"
    assert [[b["id"] for b in w["batons"]] for w in disk["waves"]] == [
        [b["id"] for b in w["batons"]] for w in staged["waves"]
    ]


def test_staged_from_disk_reports_each_missing_file_as_none(tmp_path):
    none = bs.staged_from_disk(tmp_path, "rm-test", TRAIL)
    assert none["gate_report_path"] is None and none["approval_record"] is None and none["waves"] == []
    _freeze(tmp_path, {"batons": [], "waves": []})
    report_only = bs.staged_from_disk(tmp_path, "rm-test", TRAIL)
    assert report_only["gate_report_path"] and report_only["approval_record"] is None
    (tmp_path / TRAIL).mkdir(parents=True)
    (tmp_path / TRAIL / "approval.json").write_text(
        json.dumps({"verdict": "declined", "recorded_at": "2026-11-10T00:00:00Z"}), encoding="utf-8"
    )
    assert bs.staged_from_disk(tmp_path, "rm-test", TRAIL)["approval_record"] is None
    (tmp_path / TRAIL / "approval.json").write_text(
        json.dumps({"verdict": "approved", "recorded_at": "2026-11-10T00:00:00Z"}), encoding="utf-8"
    )
    both = bs.staged_from_disk(tmp_path, "rm-test", TRAIL)
    assert both["approval_record"] == {"path": f"{TRAIL}/approval.json", "recorded_at": "2026-11-10T00:00:00Z"}


def test_staged_from_disk_refuses_corrupt_json_and_ignores_non_dict_approval(tmp_path):
    (tmp_path / TRAIL).mkdir(parents=True)
    approval = tmp_path / TRAIL / "approval.json"
    approval.write_text("{not json", encoding="utf-8")
    with pytest.raises(bs.BlitzStageRefused):
        bs.staged_from_disk(tmp_path, "rm-test", TRAIL)
    approval.write_text("[1]", encoding="utf-8")
    assert bs.staged_from_disk(tmp_path, "rm-test", TRAIL)["approval_record"] is None
    approval.write_text(json.dumps({"verdict": "approved", "recorded_at": "t"}), encoding="utf-8")
    report = _freeze(tmp_path, {"batons": [], "waves": []})
    (tmp_path / bs.record_homes.record_path("", "plan-blitz", f"rm-test/{bs.GATE_REPORT_NAME}")).write_text(
        "{bad", encoding="utf-8"
    )
    with pytest.raises(bs.BlitzStageRefused):
        bs.staged_from_disk(tmp_path, "rm-test", TRAIL)


@pytest.mark.parametrize(
    "roadmap_id,trail",
    [("../x", "scratch/t"), ("a/b", "scratch/t"), ("rm-test", "../x"), ("rm-test", "/abs")],
)
def test_staged_from_disk_refuses_names_that_climb_or_are_absolute(tmp_path, roadmap_id, trail):
    with pytest.raises(bs.BlitzStageRefused):
        bs.staged_from_disk(tmp_path, roadmap_id, trail)


def test_rerun_duplicates_no_stub(tmp_path, roadmap):
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    files_before = sorted(p.name for p in (tmp_path / "state" / "handoffs").rglob("*.md"))
    second = bs.stage_roadmap(tmp_path, str(roadmap))
    assert sorted(p.name for p in (tmp_path / "state" / "handoffs").rglob("*.md")) == files_before
    assert all(s["created"] is False for s in second["stubs"])
    assert [s["stub_id"] for s in second["stubs"]] == [s["stub_id"] for s in first["stubs"]]


def test_refire_over_skeletal_stubs_decides_to_fill_them(tmp_path, roadmap):
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    assert first["fill_stubs"]["decision"] == "fill-skeletal"
    second = bs.stage_roadmap(tmp_path, str(roadmap))
    assert all(s["created"] is False and s["fill"] == "skeletal" for s in second["stubs"])
    assert second["fill_stubs"]["decision"] == "fill-skeletal"
    assert sorted(second["fill_stubs"]["skeletal_paths"]) == sorted(s["path"] for s in second["stubs"])


def test_refire_over_filled_stubs_counts_them_filled(tmp_path, roadmap):
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    for s in first["stubs"]:
        path = tmp_path / s["path"]
        text = path.read_text(encoding="utf-8")
        assert "PLACEHOLDER — replace with one-line stub summary" in text
        path.write_text(
            text.replace("PLACEHOLDER — replace with one-line stub summary (≤140 chars)", "Real summary"),
            encoding="utf-8",
        )
    second = bs.stage_roadmap(tmp_path, str(roadmap))
    assert all(s["created"] is False and s["fill"] == "filled" for s in second["stubs"])
    assert second["fill_stubs"] == {"decision": "already-filled", "skeletal_paths": []}


def test_cycle_is_refused(tmp_path, roadmap):
    (roadmap / "clusters.md").write_text(
        "## C1 — a\n**loe:** M\n**blocked_by:** C2.\n\n## C2 — b\n**loe:** M\n**blocked_by:** C1.\n", encoding="utf-8"
    )
    with pytest.raises(bs.BlitzStageRefused, match="cycle"):
        bs.stage_roadmap(tmp_path, str(roadmap))


def _edges_of(body: str):
    text = "## C1 — a\n**loe:** M\n\n## C2 — b\n**loe:** M\n" + body + "\n\n## C3 — c\n**loe:** M\n"
    return bs._cluster_edges(bs.parse_clusters(text))


@pytest.mark.parametrize(
    "line,expected",
    [
        ("**blocked_by:** C1.", [{"from": "C2", "to": "C1"}]),
        ("**blocked_by:** C1 and C3", [{"from": "C2", "to": "C1"}, {"from": "C2", "to": "C3"}]),
        ("**blocked_by:** C1; C3", [{"from": "C2", "to": "C1"}, {"from": "C2", "to": "C3"}]),
        ("**blocked_by:** `C1`, C3", [{"from": "C2", "to": "C1"}, {"from": "C2", "to": "C3"}]),
        ("**blocked_by:** none (C1 reviewed this)", []),
        ("**blocked_by:** (see C1)", []),
        ("**blocked_by:** waits on C1 to land", []),
        ("**blocked_by:** C1 (reviewer: also C3 maybe)", [{"from": "C2", "to": "C1"}]),
        ("**blocks:** C3.", [{"from": "C3", "to": "C2"}]),
        ("**blocks:** nothing (C1 unaffected)", []),
        ("**blocks:** after C1 ships, C3 starts", []),
        ("**blocks:** C1 (note: C3 too)", [{"from": "C1", "to": "C2"}]),
    ],
)
def test_only_structured_entries_yield_edges(line, expected):
    assert _edges_of(line) == expected


def test_op_wraps_the_library(tmp_path, roadmap):
    from coordinator_core.ops.roadmap_blitz_stage import _handler

    reply = _handler({"roadmap": str(roadmap)}, repo_root=tmp_path / ".git")
    assert len(reply["stubs"]) == 4
    with pytest.raises(ValueError, match="roadmap is required"):
        _handler({}, repo_root=tmp_path / ".git")


def _gate_listing_stubs(monkeypatch, tmp_path, held_ids, hold_text=None):
    """Gate fake that lists every staged rmt stub as a ready baton, except ``held_ids`` which it
    reports under ``held`` (gate_v2's shape: held records are not batons)."""
    from coordinator_core.roadmap import gate_v2

    def fake(root, **kwargs):
        paths = {
            p.name.split("_roadmap-")[1][:-3]: p.relative_to(tmp_path).as_posix()
            for p in (tmp_path / "state" / "handoffs").rglob("*_roadmap-rmt-*.md")
        }
        for sid in held_ids:
            p = tmp_path / paths[sid]
            p.write_text(p.read_text(encoding="utf-8").replace("\n---\n", f"\n{hold_text}\n---\n", 1), encoding="utf-8")
        ready = [sid for sid in sorted(paths) if sid not in held_ids]
        return {
            "batons": [{"id": sid, "path": paths[sid], "title": sid, "sized": True} for sid in ready],
            "waves": [ready],
            "held": sorted(paths[sid] for sid in held_ids),
        }

    monkeypatch.setattr(gate_v2, "compute_gate_report", fake)


def test_a_held_stub_is_reported_held_with_its_reason_and_outside_every_wave(tmp_path, roadmap, monkeypatch):
    _gate_listing_stubs(monkeypatch, tmp_path, {"rmt-02"}, "plan_blitz_hold_reason: restate against an APM bar")
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    (held,) = reply["held"]
    assert held["stub_id"] == "rmt-02" and held["reason"] == "restate against an APM bar"
    by_id = {s["stub_id"]: s for s in reply["stubs"]}
    assert by_id["rmt-02"]["held"] is True and by_id["rmt-02"]["hold_reason"] == held["reason"]
    assert by_id["rmt-01"]["held"] is False
    assert (tmp_path / held["path"]).is_file()
    in_waves = {b["path"] for w in reply["waves"] for b in w["batons"]}
    assert held["path"] not in in_waves and len(in_waves) == 3


def test_held_stub_is_dropped_from_waves_even_if_a_report_lists_it(tmp_path, roadmap, monkeypatch):
    from coordinator_core.roadmap import gate_v2

    def fake(root, **kwargs):
        (p,) = (tmp_path / "state" / "handoffs").rglob("*_roadmap-rmt-01.md")
        rel = p.relative_to(tmp_path).as_posix()
        return {"batons": [{"id": "b1", "path": rel}], "waves": [["b1"]], "held": [rel]}

    monkeypatch.setattr(gate_v2, "compute_gate_report", fake)
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["waves"] == [{"index": 0, "batons": []}]
    assert [h["stub_id"] for h in reply["held"]] == ["rmt-01"]


def test_a_cleared_hold_stages_ready(tmp_path, roadmap, monkeypatch):
    _gate_listing_stubs(monkeypatch, tmp_path, set())
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["held"] == [] and all(s["held"] is False for s in reply["stubs"])
    assert len([b for w in reply["waves"] for b in w["batons"]]) == 4


def test_op_returns_the_held_disposition(tmp_path, roadmap, monkeypatch):
    from coordinator_core.ops.roadmap_blitz_stage import _handler

    _gate_listing_stubs(monkeypatch, tmp_path, {"rmt-03"}, "plan_blitz_hold_reason: wait")
    reply = _handler({"roadmap": str(roadmap)}, repo_root=tmp_path / ".git")
    assert [h["stub_id"] for h in reply["held"]] == ["rmt-03"]
    assert all(b["id"] != "rmt-03" for w in reply["waves"] for b in w["batons"])


def test_stubs_commit_with_explicit_paths_then_the_gate_report_commits_alone(tmp_path, roadmap, commit_calls):
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert len(commit_calls) == 2
    stub_and_sizing = [p for s in reply["stubs"] for p in (s["path"], s["sizing_object"]) if p]
    assert commit_calls[0]["paths"] == stub_and_sizing
    assert commit_calls[1]["paths"] == [_new_report_rel()]
    assert [c["sha"] for c in reply["commits"]] == ["sha1", "sha2"]
    assert reply["commit_error"] is None


def test_no_commit_leaves_everything_uncommitted(tmp_path, roadmap, commit_calls):
    reply = bs.stage_roadmap(tmp_path, str(roadmap), commit=False)
    assert commit_calls == [] and reply["commits"] == []


def test_rerun_commits_nothing(tmp_path, roadmap, commit_calls):
    bs.stage_roadmap(tmp_path, str(roadmap))
    commit_calls.clear()
    bs.stage_roadmap(tmp_path, str(roadmap))
    assert commit_calls == []


def test_a_failed_commit_is_reported_and_defers_the_report(tmp_path, roadmap, monkeypatch):
    from coordinator_core.roadmap import gate_v2

    monkeypatch.setattr(bs, "_commit_paths", lambda *a: {"committed": False, "error": "peer hold"})
    handoffs = tmp_path / "state" / "handoffs"
    monkeypatch.setattr(
        gate_v2,
        "compute_gate_report",
        lambda root, **k: {
            "batons": [],
            "waves": [],
            "untracked": [{"path": p.relative_to(tmp_path).as_posix()} for p in handoffs.rglob("*roadmap-*.md")],
        },
    )
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["commit_error"] == "peer hold"
    assert reply["gate_report_path"] is None
    assert reply["gate_report_state"] == "deferred-untracked"


def test_untracked_path_strings_defer_the_report_without_crashing(tmp_path, roadmap, monkeypatch):
    from coordinator_core.roadmap import gate_v2

    monkeypatch.setattr(bs, "_commit_paths", lambda *a: {"committed": False, "error": "peer hold"})
    handoffs = tmp_path / "state" / "handoffs"
    monkeypatch.setattr(
        gate_v2,
        "compute_gate_report",
        lambda root, **k: {
            "batons": [],
            "waves": [],
            "untracked": [p.relative_to(tmp_path).as_posix() for p in handoffs.rglob("*roadmap-*.md")],
        },
    )
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert reply["gate_report_path"] is None
    assert reply["gate_report_state"] == "deferred-untracked"
    assert reply["untracked_stubs"]


def test_each_sized_baton_gets_its_own_linked_sizing_object(tmp_path, roadmap):
    import yaml

    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    sized = [s for s in reply["stubs"] if s["loe"]]
    paths = [s["sizing_object"] for s in sized]
    assert len(sized) >= 2 and len(set(paths)) == len(paths)
    for stub in sized:
        record = yaml.safe_load((tmp_path / stub["sizing_object"]).read_text(encoding="utf-8"))
        assert record["estimate"]["tshirt"] == stub["loe"]
        assert record["route"] == reply["folds"]["routes"][stub["stub_id"]]
        assert record["status"] == "routed"
        assert record["premise"]["provenance"] == "read"
        assert "clusters.md § " + ", ".join(stub["covers"]) in record["premise"]["evidence"]
        assert record["deliverable_id"] == stub["deliverable_id"]
        assert f'sizing_object: "{stub["sizing_object"]}"' in _fm(tmp_path / stub["path"])
    assert len({yaml.safe_load((tmp_path / p).read_text(encoding="utf-8"))["deliverable_id"] for p in paths}) == len(paths)


def test_blocker_free_stub_is_born_ready_to_fire_with_no_placeholder_notes(tmp_path, roadmap):
    reply = bs.stage_roadmap(tmp_path, str(roadmap / "OVERVIEW.md"))
    by_cluster = {s["cluster"]: s for s in reply["stubs"]}
    free = _fm(tmp_path / by_cluster["C1"]["path"])
    assert "deployment_state: ready_to_fire" in free
    assert "blocking_notes" not in free
    gated = _fm(tmp_path / by_cluster["C2"]["path"])
    assert "deployment_state: awaiting_gate" in gated and "blocking_notes" not in gated


APPROVED = {"verdict": "approved", "approver": "pm", "utterance": "ship it"}
TRAIL = "scratch/warp/run-1/trail"


def test_no_approval_reply_carries_no_approval_fields(tmp_path, roadmap):
    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    assert not {"approval_record", "overview_stamped", "declined"} & set(reply)
    assert "_report" not in reply


def test_approved_records_stamps_and_commits_roadmap_artifacts_with_the_stubs(tmp_path, roadmap, commit_calls):
    reply = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    record = json.loads((tmp_path / TRAIL / "approval.json").read_text(encoding="utf-8"))
    assert record["verdict"] == "approved" and record["recorded_at"].endswith("Z")
    assert reply["approval_record"] == {"path": f"{TRAIL}/approval.json", "recorded_at": record["recorded_at"]}
    assert reply["overview_stamped"] is True and reply["declined"] is False
    fm = _fm(roadmap / "OVERVIEW.md")
    assert 'status: "final-approved"' in fm and 'approver: "pm"' in fm
    assert 'approval_utterance: "ship it"' in fm and "roadmap_id: rm-test" in fm
    rel = roadmap.relative_to(tmp_path).as_posix()
    assert {f"{rel}/OVERVIEW.md", f"{rel}/clusters.md", f"{rel}/reconciliation.md"} <= set(commit_calls[0]["paths"])
    assert [[b["id"] for b in w["batons"]] for w in reply["waves"]] == [["b1"]]


def test_approval_by_ruling_stamps_the_ruling(tmp_path, roadmap):
    bs.stage_roadmap(
        tmp_path, str(roadmap), approval={"verdict": "approved", "approver": "apm", "ruling": "R7"}, trail_dir=TRAIL
    )
    assert 'approval_utterance: "R7"' in _fm(roadmap / "OVERVIEW.md")


def test_declined_records_and_stages_nothing(tmp_path, roadmap, commit_calls):
    reply = bs.stage_roadmap(
        tmp_path, str(roadmap), approval={**APPROVED, "verdict": "declined"}, trail_dir=TRAIL
    )
    assert reply["declined"] is True and reply["stubs"] == [] and reply["commits"] == []
    assert (tmp_path / TRAIL / "approval.json").is_file()
    assert commit_calls == [] and not (tmp_path / "state" / "handoffs").exists()
    assert "final-approved" not in (roadmap / "OVERVIEW.md").read_text(encoding="utf-8")


def test_declined_ruling_on_an_invalid_roadmap_records_nothing(tmp_path, roadmap):
    (roadmap / "clusters.md").unlink()
    with pytest.raises(bs.BlitzStageRefused):
        bs.stage_roadmap(tmp_path, str(roadmap), approval={**APPROVED, "verdict": "declined"}, trail_dir=TRAIL)
    assert not (tmp_path / TRAIL / "approval.json").exists()


def test_approved_rerun_keeps_the_first_record(tmp_path, roadmap):
    first = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    again = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    assert again["approval_record"] == first["approval_record"]


def test_changed_since_index_drops_a_tracked_unchanged_path(tmp_path, monkeypatch):
    import hashlib

    from coordinator_core.git import git_state

    (tmp_path / "a.md").write_text("same", encoding="utf-8")
    (tmp_path / "b.md").write_text("new", encoding="utf-8")
    blob = hashlib.sha1(b"blob 4\0same").hexdigest()
    entry = type("E", (), {"sha": blob})()
    monkeypatch.setattr(git_state, "read_index", lambda root: {"a.md": entry, "b.md": type("E", (), {"sha": "0"})()})
    assert bs._changed_since_index(tmp_path, ["a.md", "b.md", "c.md"]) == ["b.md", "c.md"]


def test_run_interaction_mode_is_written_on_each_minted_sizing(tmp_path, roadmap):
    import yaml

    reply = bs.stage_roadmap(tmp_path, str(roadmap), interaction_mode="ceo")
    paths = [s["sizing_object"] for s in reply["stubs"] if s.get("sizing_object")]
    assert paths
    for p in paths:
        assert yaml.safe_load((tmp_path / p).read_text(encoding="utf-8"))["interaction_mode"] == "ceo"


def test_no_run_mode_leaves_minted_sizings_without_one(tmp_path, roadmap):
    import yaml

    reply = bs.stage_roadmap(tmp_path, str(roadmap))
    for s in reply["stubs"]:
        if s.get("sizing_object"):
            assert "interaction_mode" not in yaml.safe_load((tmp_path / s["sizing_object"]).read_text(encoding="utf-8"))


def _bucket_clusters(n: int) -> str:
    """`## B2-NN — Title` sections as a bucket roadmap writes them; every cluster blocked by B2-01."""
    out = ["# Clusters: bucket 2\n\nStub slug prefix: `b2fit`\n"]
    for i in range(1, n + 1):
        blocked = "none" if i == 1 else "B2-01"
        out.append(f"## B2-{i:02d} — Title number {i}\n\n**loe:** M\n**blocked_by:** {blocked}\n**external:** no\n")
    return "\n".join(out)


def _bucket_recon(n: int, defer: set, drop: set) -> str:
    rows = ["| Cluster | Title | Verdict | Rows |", "|---|---|---|---|"]
    for i in range(1, n + 1):
        verdict = "DEFER" if i in defer else "DROP" if i in drop else "KEEP"
        cell = verdict if verdict == "DEFER" else f"**{verdict}**" if verdict == "DROP" else "KEEP"
        rows.append(f"| B2-{i:02d} | Title number {i} | {cell} | 3 | r |")
    return "\n".join(rows) + "\n"


def test_hyphenated_cluster_ids_parse_whole():
    got = bs.parse_clusters(_bucket_clusters(3))
    assert [s["id"] for s in got] == ["B2-01", "B2-02", "B2-03"]
    assert got[1]["blocked_by_tokens"] == ["B2-01"]


def test_bucket_roadmap_stages_one_distinct_stub_per_keep_cluster(tmp_path):
    run = _make_roadmap(tmp_path, "2026-11-02-3aa3c0-2-bucket2-fit-solve", _bucket_clusters(18))
    (run / "reconciliation.md").write_text(_bucket_recon(18, {5}, {17, 18}), encoding="utf-8")
    reply = bs.stage_roadmap(tmp_path, str(run / "OVERVIEW.md"))
    covered = {c for s in reply["stubs"] for c in s["covers"]}
    assert covered == {f"B2-{i:02d}" for i in range(1, 19)} - {"B2-05", "B2-17", "B2-18"}
    ids = [s["stub_id"] for s in reply["stubs"]]
    assert len(ids) == len(set(ids)) and all(i.startswith("b2fit-") for i in ids)
    assert len(list((tmp_path / "state" / "handoffs").rglob("*roadmap-b2fit-*.md"))) == len(ids)


def test_an_earlier_new_cluster_does_not_renumber_existing_stubs(tmp_path, roadmap, monkeypatch):
    monkeypatch.setattr(bs, "_freeze_gate_report", lambda *a, **k: {"gate_report_state": "deferred-untracked"})
    first = bs.stage_roadmap(tmp_path, str(roadmap), commit=False)
    initial = {stub["label"]: stub["stub_id"] for stub in first["stubs"]}
    extra = "\n## C0 — Independent discovery\n**loe:** M\n"
    (roadmap / "clusters.md").write_text(CLUSTERS + extra, encoding="utf-8")
    (roadmap / "reconciliation.md").write_text(RECON + "| C0 | **KEEP** |\n", encoding="utf-8")
    later = bs.stage_roadmap(tmp_path, str(roadmap), commit=False)
    actual = {stub["label"]: stub["stub_id"] for stub in later["stubs"]}
    assert actual == {**initial, "C0": "rmt-05"}
    assert [stub["label"] for stub in later["stubs"] if stub["created"]] == ["C0"]


def test_changed_graph_refuses_before_stubs_or_approval_change(tmp_path, roadmap, commit_calls):
    first = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    commit_calls.clear()
    approval = tmp_path / TRAIL / "approval.json"
    persisted = approval.read_bytes()
    existing = set((tmp_path / "state/handoffs").rglob("*.md"))
    (roadmap / "clusters.md").write_text(CLUSTERS + "\n## C0 — New scope\n**loe:** M\n", encoding="utf-8")
    (roadmap / "reconciliation.md").write_text(RECON + "| C0 | **KEEP** |\n", encoding="utf-8")
    with pytest.raises(bs.BlitzStageRefused, match="stale frozen gate"):
        bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    assert approval.read_bytes() == persisted
    assert (tmp_path / first["gate_report_path"]).is_file()
    assert set((tmp_path / "state/handoffs").rglob("*.md")) == existing
    assert not commit_calls


def test_changed_approval_refuses_without_an_existing_gate(tmp_path, roadmap, monkeypatch):
    monkeypatch.setattr(bs, "_freeze_gate_report", lambda *a, **k: {"gate_report_state": "deferred-untracked"})
    bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    approval = tmp_path / TRAIL / "approval.json"
    persisted = approval.read_bytes()
    with pytest.raises(bs.BlitzStageRefused, match="stale approval"):
        bs.stage_roadmap(tmp_path, str(roadmap), approval={**APPROVED, "utterance": "different"}, trail_dir=TRAIL)
    assert approval.read_bytes() == persisted


def test_an_identical_restage_with_approval_is_idempotent(tmp_path, roadmap, commit_calls):
    first = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    commit_calls.clear()
    again = bs.stage_roadmap(tmp_path, str(roadmap), approval=APPROVED, trail_dir=TRAIL)
    assert again["gate_report_state"] == "already-frozen"
    assert again["approval_record"] == first["approval_record"]
    assert [(s["stub_id"], s["path"]) for s in again["stubs"]] == [(s["stub_id"], s["path"]) for s in first["stubs"]]
    assert not any(s["created"] for s in again["stubs"])


def test_new_prerequisite_refuses_before_rewriting_existing_stubs(tmp_path, roadmap, commit_calls):
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    old = {row["path"]: (tmp_path / row["path"]).read_bytes() for row in first["stubs"]}
    commit_calls.clear()
    modified = CLUSTERS.replace("**blocked_by:** none inside the roadmap.", "**blocked_by:** C0.")
    (roadmap / "clusters.md").write_text(modified + "\n## C0 — New prerequisite\n**loe:** M\n", encoding="utf-8")
    (roadmap / "reconciliation.md").write_text(RECON + "| C0 | **KEEP** |\n", encoding="utf-8")
    with pytest.raises(bs.BlitzStageRefused, match="changed dependency metadata"):
        bs.stage_roadmap(tmp_path, str(roadmap))
    assert {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in (tmp_path / "state/handoffs").rglob("*.md")} == old
    assert not commit_calls


def test_changed_cover_is_refused_even_before_gate_freeze(tmp_path, roadmap, monkeypatch, commit_calls):
    monkeypatch.setattr(bs, "_freeze_gate_report", lambda *a, **k: {"gate_report_state": "deferred-untracked"})
    first = bs.stage_roadmap(tmp_path, str(roadmap))
    file = tmp_path / first["stubs"][0]["path"]
    original = file.read_text(encoding="utf-8")
    file.write_text(original.replace('covers:\n  - "C1"', 'covers:\n  - "C0"'), encoding="utf-8")
    commit_calls.clear()
    with pytest.raises(bs.BlitzStageRefused, match="covers differ"):
        bs.stage_roadmap(tmp_path, str(roadmap))
    assert not commit_calls
