"""The derivation gate refuses a slice that projects an empty child register from a nonempty
parent register, naming the slice, before any child sizing is written."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import ask_fanout as mod
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.sizing_intake_contract import intake_record
from coordinator_core.session_baton import store

pytestmark = pytest.mark.complete

SID = "sid-empty-child"
PARENT_CRITERION = "every slice lands"
PARENT_REL = "state/sizings/2026-12-03-parent.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "hub" / SID).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    assert PT.append_turn("fan this out", session_id=SID)["ok"]
    return tmp_path


def _parent(repo: Path, rows: list[str]) -> str:
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": "sizing-object", "name": "parent", "intent": "bundle", "intent_source": "pm-verbatim",
        "estimate": {"tshirt": "XL", "provisional": True}, "route": "pm-decision", "detents": [], "fork": None,
        "xl_exit": "fan_out", "status": "routed", "interaction_mode": "pm",
        "exit_criterion": {"statement": PARENT_CRITERION, "accepted": None},
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 0, "text": "fan this out"}],
        rr.REGISTER_KEY: {rr.ROWS_KEY: [
            {rr.ROW_ID: r, rr.ROW_TEXT: f"text of {r}", rr.ROW_ANCHOR: "pm_verbatims",
             rr.ROW_SURFACE: "internal", rr.ROW_STATUS: "open", rr.ROW_CLAIMED_BY: []} for r in rows
        ]},
    }
    (repo / PARENT_REL).write_text(yaml.safe_dump(doc), encoding="utf-8")
    return PARENT_REL


def _child_sizings(repo: Path) -> list[str]:
    return sorted(
        p.relative_to(repo).as_posix()
        for p in (repo / "state" / "sizings").rglob("*.yaml")
        if p.relative_to(repo).as_posix() != PARENT_REL
    )


def _nothing_written(repo: Path) -> None:
    assert _child_sizings(repo) == []
    assert not list(repo.glob(c.parent_record_rel("*")))
    assert not (repo / mod.STAGING_REL).exists()


def _comp(label, rows, estimate: str = "M") -> dict:
    return {"label": label, "ask": f"do {label}", "rows": rows, "estimate": estimate,
            "exit_criterion": f"{label} is done", "writes": [f"pkg/{label}"]}


def _carrier(rows: list[str]) -> dict:
    return {"label": c.SEAM_PASS_LABEL, "ask": "ignored", "rows": rows}


def _slices_arm(repo: Path, parent: str, slices: list[dict]) -> dict:
    return mod.fanout({"session_id": SID, "parent_sizing": parent, "slices": slices}, repo)


def _fan_out(repo: Path, parent: str, slices: list[dict]) -> dict:
    return mod.fanout({"fan_out": True, "session_id": SID, "parent_sizing": parent, "slices": slices}, repo)


def test_slices_arm_refuses_and_names_each_empty_projecting_slice(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    out = mod._handler({"session_id": SID, "parent_sizing": parent, "slices": [
        {"label": "a", "ask": "do a", "rows": ["R1", "R2", "R3"]},
        {"label": "b", "ask": "do b", "rows": []},
        {"label": "c", "ask": "do c", "rows": []},
    ]}, repo)
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "Empty child register" in out["error"] and "slices b, c" in out["error"]
    assert "parent register with 3 rows" in out["error"]
    _nothing_written(repo)


def test_slices_arm_admits_slices_claiming_every_row(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    out = _slices_arm(repo, parent, [
        {"label": "a", "ask": "do a", "rows": ["R1"]},
        {"label": "b", "ask": "do b", "rows": ["R2", "R3"]},
    ])
    assert out["exit_code"] == 0, out
    assert len(_child_sizings(repo)) == 2
    for rel, expected in zip(out["ready"], (["R1"], ["R2", "R3"])):
        doc = yaml.safe_load((repo / rel["sizing"]).read_text(encoding="utf-8"))
        assert [r[rr.ROW_ID] for r in doc[rr.REGISTER_KEY][rr.ROWS_KEY]] == expected


def test_fan_out_refuses_a_component_with_empty_rows(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    out = _fan_out(repo, parent, [
        _comp("a", ["R1"]), _comp("b", []), _carrier(["R2", "R3"]),
    ])
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "Empty child register" in out["error"] and "slice b" in out["error"]
    assert "parent register with 3 rows" in out["error"]
    _nothing_written(repo)


def test_fan_out_without_a_seam_carrier_refuses_naming_the_seam_pass(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    out = _fan_out(repo, parent, [
        _comp("a", ["R1"]), _comp("b", ["R2", "R3"]),
    ])
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "Empty child register" in out["error"] and c.SEAM_PASS_LABEL in out["error"]
    _nothing_written(repo)


def test_fan_out_with_a_carrier_admits_the_split(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    out = _fan_out(repo, parent, [
        _comp("a", ["R1"]), _comp("b", ["R2"]), _carrier(["R3"]),
    ])
    assert out["exit_code"] == 0, out
    assert [r["label"] for r in out["runs"]] == ["a", "b", c.SEAM_PASS_LABEL]
    seam_rel = next(p for p in _child_sizings(repo) if p.endswith("-seam-pass.yaml"))
    seam = yaml.safe_load((repo / seam_rel).read_text(encoding="utf-8"))
    assert [r[rr.ROW_ID] for r in seam[rr.REGISTER_KEY][rr.ROWS_KEY]] == ["R3"]


def test_sizings_arm_refuses_a_provided_child_sizing_with_empty_rows(repo: Path) -> None:
    rec = intake_record(name="child", turn={"text": "do the thing", "turn": 1}, today="2026-12-03")
    rec["interaction_mode"] = "pm"
    rec["plan"] = "docs/plans/2026-12-03-child.md"
    rec[rr.REGISTER_KEY] = {
        rr.SOURCES_KEY: [{"doc": "docs/plans/2026-12-03-child.md", "ref": "fixture"}],
        rr.ROWS_KEY: [],
    }
    rel = "state/sizings/2026-12-03-child.yaml"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(yaml.safe_dump(rec, sort_keys=False), encoding="utf-8")
    before = {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    out = mod.fanout({"sizings": [{"sizing": rel, "writes": ["pkg/child"]}]}, repo)
    assert out["exit_code"] == 1 and out["applied"] is False
    assert "requirement_register" in out["error"] and "failed schema validation" in out["error"]
    after = {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert after == before
