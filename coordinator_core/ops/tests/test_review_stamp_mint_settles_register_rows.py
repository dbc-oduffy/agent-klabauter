"""An ordinary review-stamp mint settles the register rows its met verdict judged, with no rejudge."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import review_stamp as m
from coordinator_core.ops.requirement_register import read_register
from coordinator_core.ops.tests.test_review_stamp_superseding_record import _NOT_RUN, _git
from coordinator_core.ops.tests.test_sizing_ship import _init_repo, _run

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

PLAN_ID = "pln-fixture-mint-rows-000001"
PLAN_REL = "docs/plans/2026-11/p.md"
SIZING_REL = "state/sizings/2026-11/s.yaml"
STEM = "pln-fixture.review-wave-bookkeeping"
FORMS = ["run_record", "superseding_record"]


def _row(rid: str) -> dict:
    return {"id": rid, "source_text": f"text {rid}", "anchor": "relayed", "surface": "internal",
            "status": "open", "claimed_by": [PLAN_REL] if rid == "R1" else [], "wired": False}


def _met(rid: str, **over) -> dict:
    row = {"id": rid, "claim": "this-plan", "status": "met", "surface": "internal", "wired": True,
           "observed_ref": f"tool --check {rid}"}
    row.update(over)
    return row


def _repo(tmp_path: Path, *, register: bool = True) -> Path:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sizing = {
        "schema": "sizing-object", "intent": "Test intent.", "estimate": {"tshirt": "M", "provisional": True},
        "route": "spec-dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "routed",
        "premise": {"provenance": "read", "evidence": "fixture"},
    }
    if register:
        sizing["requirement_register"] = {
            "sources": [{"doc": "brief.md", "ref": "r@abc"}], "rows": [_row("R1"), _row("R2")],
        }
    (repo / SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    (repo / PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN_REL).write_text(
        textwrap.dedent(
            f"""\
            ---
            title: T
            status: executing
            plan_id: {PLAN_ID}
            sizing_object: {SIZING_REL}
            scope:
              - {PLAN_REL}
            ---

            Body.
            """
        ),
        encoding="utf-8",
    )
    (repo / "state" / "lessons").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "lessons" / "a.md").write_text("lesson\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"work\n\nInline-Review: applies {STEM}")
    return repo


def _record(repo: Path, form: str, rows, **over) -> dict:
    """Write the verdict record for `form`; returns the mint keywords that select it."""
    head = _git(repo, "rev-parse", "HEAD")
    criterion = {"status": "met", "observation": "ok", "sidecar": None}
    if rows is not None:
        criterion["register_rows"] = rows
    data = {
        "plan_id": PLAN_ID,
        "unresolved": [], "confinement_violations": 0, "fixes_applied": 0, "slices": 1,
        "brief_conformance": {"items": 0, "met": 0, "unmet": 0},
        "prep": {"run_base_sha": head, "product_files": 0, "foreign_claims": [],
                 "slice_files": ["state/lessons/a.md"]},
        "delivery": {"verdict": "PASS", "product_files": 0, "claims_unbacked": 0},
        "tests": _NOT_RUN,
        "criterion": criterion,
        "prep_sidecar": None,
        **over,
    }
    if form == "superseding_record":
        data = {"kind": "superseding-review", "commit_range": {"base": head, "head": head},
                "supersedes": None, **data}
        path = repo / "state" / "superseding-reviews" / "2026-11" / "rec.md"
    else:
        path = repo / ".coordinator-local" / "subagent-share" / "sess-1" / f"{STEM}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n" + "\n".join(f"{k}: {json.dumps(v)}" for k, v in data.items()) + "\n---\n\nbody\n",
        encoding="utf-8",
    )
    return {"superseding_record": path} if form == "superseding_record" else {}


def _mint(repo: Path, kw: dict, **over) -> dict:
    report: dict = {}
    m.mint(repo / PLAN_REL, repo, build_test_path=None, report=report, **kw, **over)
    return report


def _rows(repo: Path) -> dict:
    register = read_register((repo / SIZING_REL).read_text(encoding="utf-8"))
    return {r["id"]: r for r in register.rows}


@pytest.mark.parametrize("form", FORMS)
def test_a_met_mint_settles_the_judged_rows_and_ship_passes(tmp_path, form):
    repo = _repo(tmp_path)
    kw = _record(repo, form, [_met("R1"), _met("R2")])

    report = _mint(repo, kw)

    rows = _rows(repo)
    for rid in ("R1", "R2"):
        assert rows[rid]["status"] == "met" and rows[rid]["wired"] is True
        assert PLAN_REL in rows[rid]["claimed_by"] and len(rows[rid]["met_by"]) == 1
    assert report["register_open"] == []
    shipped = _run({"sizing_path": SIZING_REL}, repo_root=repo / ".git")
    assert shipped["exit_code"] == 0 and shipped["applied"] is True, shipped


@pytest.mark.parametrize("form", FORMS)
def test_a_repeat_mint_changes_no_row(tmp_path, form):
    repo = _repo(tmp_path)
    kw = _record(repo, form, [_met("R1"), _met("R2")])
    _mint(repo, kw)
    before = (repo / SIZING_REL).read_bytes()

    _mint(repo, kw)

    assert (repo / SIZING_REL).read_bytes() == before


@pytest.mark.parametrize(
    "short",
    [
        {"status": "partial"}, {"wired": False}, {"observed_ref": ""}, {"claim": "other-plan"},
        {"evidence_entry_point": "hand-built-fixture"},
    ],
)
def test_a_row_not_judged_met_wired_and_observed_stays_open_and_is_named(tmp_path, short):
    repo = _repo(tmp_path)
    kw = _record(repo, "superseding_record", [_met("R1"), _met("R2", **short)])

    report = _mint(repo, kw)

    rows = _rows(repo)
    assert rows["R1"]["status"] == "met"
    assert rows["R2"] == _row("R2")
    assert report["register_open"] == ["R2"]


@pytest.mark.parametrize(
    ("frontmatter", "still_open"),
    [
        ("wiring:\n  - id: w\n    produces: [x]\n    register_rows: [R2]\n", ["R2"]),
        (f"register_claims:\n  sizing: {SIZING_REL}\n  pins: {{R1: 'sha256:0'}}\n", ["R1", "R2"]),
    ],
    ids=["producer-without-consumer-observation", "pin-drift"],
)
def test_the_plan_frontmatter_can_hold_a_judged_row_open(tmp_path, frontmatter, still_open):
    repo = _repo(tmp_path)
    plan = repo / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("scope:\n", frontmatter + "scope:\n"), encoding="utf-8")
    kw = _record(repo, "superseding_record", [_met("R1"), _met("R2")])

    report = _mint(repo, kw)

    assert report["register_open"] == still_open


@pytest.mark.parametrize("rows", [None, []])
def test_a_verdict_with_no_row_judgements_settles_nothing_and_names_the_open_rows(tmp_path, rows):
    repo = _repo(tmp_path)
    kw = _record(repo, "superseding_record", rows)
    before = (repo / SIZING_REL).read_bytes()

    report = _mint(repo, kw)

    assert (repo / SIZING_REL).read_bytes() == before
    assert report["register_open"] == ["R1", "R2"]


def test_a_refused_mint_writes_neither_the_stamp_nor_the_sizing(tmp_path):
    repo = _repo(tmp_path)
    kw = _record(repo, "superseding_record", [_met("R1")], confinement_violations=1)
    before = ((repo / SIZING_REL).read_bytes(), (repo / PLAN_REL).read_bytes())

    with pytest.raises(m.MintRefusal):
        _mint(repo, kw)

    assert ((repo / SIZING_REL).read_bytes(), (repo / PLAN_REL).read_bytes()) == before


def test_a_failed_register_write_refuses_and_is_reported(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import register_gate

    repo = _repo(tmp_path)
    kw = _record(repo, "superseding_record", [_met("R1")])
    monkeypatch.setattr(register_gate, "register_writeback",
                        lambda *a, **k: {"register_writeback_error": "disk says no"})
    before = (repo / PLAN_REL).read_bytes()

    with pytest.raises(m.MintRefusal, match="disk says no"):
        _mint(repo, kw)

    assert (repo / PLAN_REL).read_bytes() == before


def test_a_landing_mint_leaves_the_register_write_to_the_landing_path(tmp_path):
    repo = _repo(tmp_path)
    _record(repo, "run_record", [_met("R1")])
    record = repo / ".coordinator-local" / "subagent-share" / "sess-1" / f"{STEM}.md"
    data = m._load_sidecar(record)
    before = (repo / SIZING_REL).read_bytes()

    _mint(repo, {}, resolved=(_git(repo, "rev-parse", "HEAD"), record, data), criterion_open_ok=True)

    assert (repo / SIZING_REL).read_bytes() == before


def test_a_met_mint_settles_rows_with_a_writer_that_synthesises_no_evidence(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import register_gate

    monkeypatch.setattr(register_gate, "verdict_evidence", lambda _r, _p, judged, _s: list(judged), raising=False)
    repo = _repo(tmp_path)
    kw = _record(repo, "superseding_record", [_met("R1"), _met("R2", observed_ref="")])

    report = _mint(repo, kw)

    assert _rows(repo)["R1"]["status"] == "met" and _rows(repo)["R1"]["wired"] is True
    assert report["register_open"] == ["R2"]


def test_a_stated_reason_is_resolved_only_when_the_roster_has_a_resolver(tmp_path, monkeypatch):
    from coordinator_core.ops.review_mint import roster

    data = {"delivery_not_run": "stored"}
    monkeypatch.setattr(roster, "delivery_not_run_reason", lambda _v, _r: "resolved", raising=False)
    assert m._with_stated_reason(data, tmp_path) == {"delivery_not_run": "resolved"}

    monkeypatch.delattr(roster, "delivery_not_run_reason")
    assert m._with_stated_reason(data, tmp_path) == data


def test_a_plan_with_no_register_mints_as_before(tmp_path):
    repo = _repo(tmp_path, register=False)
    kw = _record(repo, "superseding_record", [_met("R1")])
    before = (repo / SIZING_REL).read_bytes()

    report = _mint(repo, kw)

    assert report == {}
    assert (repo / SIZING_REL).read_bytes() == before


def test_the_cli_mint_names_the_rows_left_open(tmp_path, capsys):
    repo = _repo(tmp_path)
    _record(repo, "run_record", [_met("R1")])

    assert m.main(["mint", "--plan", str(repo / PLAN_REL), "--repo-root", str(repo)]) == 0

    out = capsys.readouterr().out
    assert f"review-stamp: minted for {repo / PLAN_REL}" in out
    assert "still open" in out and "R2" in out
    assert _rows(repo)["R1"]["status"] == "met"
