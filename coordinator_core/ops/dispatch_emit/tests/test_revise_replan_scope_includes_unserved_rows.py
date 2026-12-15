"""workflow.revise's `next.replans.rows` names every register row the successor's coverage check treats as
unserved: the rows the plan omits plus the revise-minted rows it claims but no spine row serves."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_gate import _unserved_revise_rows
from coordinator_core.warp_fire import fire_command

RUN = "ask-20261015T000000-abc123"
REL = "state/sizings/2026-10-15-unserved.yaml"
PLAN = "docs/plans/2026-10-15-unserved.md"

_SPINE = (
    "# p\n\n## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: serves R1\n  change_kind: code-edit\n"
    "  surface: pkg/a.py\n  writes:\n    - pkg/a.py\n  register_rows: [R1]\n```\n"
)


def _write_plan(root: Path, claimed: list[str]) -> None:
    fm = {"title": "p", "register_claims": {"sizing": REL, "rows": claimed}}
    (root / PLAN).write_text("---\n" + yaml.safe_dump(fm) + "---\n" + _SPINE, encoding="utf-8", newline="\n")


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}, {"turn": 2, "text": "keep it fast"}],
        "plan": PLAN,
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    _write_plan(tmp_path, ["R1", "R2", "R3"])
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path


def _revise(root: Path, verbatim: str) -> dict:
    return rl._handler({"run_id": RUN, "verbatim": verbatim}, repo_root=root)


def test_replans_name_the_claimed_unserved_row_beside_the_omitted_one(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert _revise(root, "also cover Windows")["item"] == "R4"
    # The plan now claims R4 but no spine row serves it; the next revise mints R5, which the plan omits.
    _write_plan(root, ["R1", "R2", "R3", "R4"])
    out = _revise(root, "and macOS")
    assert out["item"] == "R5"
    assert out["next"] == {"kind": "refire", "call": fire_command(REL), "replans": {"plan": PLAN, "rows": ["R4", "R5"]}}
    assert "R4, R5" in out["note"]


def test_replans_match_the_resume_gate_unserved_derivation(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _revise(root, "also cover Windows")
    _write_plan(root, ["R1", "R2", "R3", "R4"])
    _revise(root, "and macOS")
    _, unclaimed = rl._unclaimed_rows(root, REL)
    gate_unserved = _unserved_revise_rows(["R4", "R5"], {}, unclaimed, SimpleNamespace(plan_rel=PLAN), root)
    assert gate_unserved == ["R4"]
    out = rl._refire(REL, root)
    assert out["next"]["replans"]["rows"] == sorted({*unclaimed, *gate_unserved})


def test_a_claimed_row_a_spine_row_serves_stays_out_of_the_replan(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _revise(root, "also cover Windows")
    _write_plan(root, ["R1", "R2", "R3", "R4"])
    plan = root / PLAN
    plan.write_text(plan.read_text(encoding="utf-8").replace("register_rows: [R1]", "register_rows: [R1, R4]"), encoding="utf-8", newline="\n")
    out = rl._refire(REL, root)
    assert out["next"] == {"kind": "refire", "call": fire_command(REL)}
