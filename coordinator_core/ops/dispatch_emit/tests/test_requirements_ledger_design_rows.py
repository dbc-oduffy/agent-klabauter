"""requirements_ledger.judge: a design-conformance row is always essential and met only on evidence."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import design_conformance as dc
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from pathlib import Path


def _ledger_gate(root, run_dir, verdict, *, plan_text=None):
    return land_run._ledger_gate(root, run_dir, verdict, None, (), {}, plan_text, {}, None, None)

RUN = "ask-20261016T000000-abc123"
REL = "state/sizings/2026-10-16-design.yaml"
BOARD = "https://claude.ai/design/p/abc123"
HIT = {"id": "settings", "board_url": BOARD, "artboards": ["A1"], "status": "designed", "paths": ["app/settings/page.tsx"]}


@pytest.fixture
def run(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    dc.mint_rows(tmp_path, REL, [HIT])
    ledger = rl.read_ledger(tmp_path, tmp_path / RECORD_DIR_ROOT / RUN)
    design = next(i for i in ledger.items if i.anchor == "design-registry:settings")
    others = [i for i in ledger.items if i is not design]
    return tmp_path, ledger, design, others


def _verdict(ledger, design, **item):
    items = [{"id": i.id, "status": "met", "evidence": "verified"} for i in ledger.items if i is not design]
    items.append({"id": design.id, **item})
    return {"items": items}


def _review(root, name: str = "review.md", reviewer: str = "coordinator:senior-front-end", verdict: str = "APPROVED") -> str:
    path = root / name
    path.write_text(
        f"---\nagent_type: {reviewer}\nverdict: {verdict}\n---\nChecked {BOARD}\n{_shot(root)}", encoding="utf-8"
    )
    return name


def _shot(root) -> str:
    """A real side-by-side image under `root`, returned as the `Side-by-side:` record line."""
    (root / "shots").mkdir(exist_ok=True)
    (root / "shots" / "sbs.png").write_bytes(b"\x89PNG\r\n")
    return "Side-by-side: shots/sbs.png\n"


def test_met_with_senior_front_end_record_passes(run) -> None:
    root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="met", met_by=_review(root)), repo_root=root)
    assert out["pass"], out


def test_met_with_ratified_deviation_passes(run) -> None:
    root, ledger, design, _ = run
    (root / "ratify.md").write_text("PM ratified\n", encoding="utf-8")
    plan = "```yaml design-deviation\n- entry: settings\n  ratified_by: ratify.md\n```\n"
    out = rl.judge(
        ledger, _verdict(ledger, design, status="met", met_by="ratify.md"), repo_root=root, plan_text=plan
    )
    assert out["pass"], out


def test_met_with_neither_fails(run) -> None:
    root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="met"), repo_root=root)
    assert not out["pass"] and out["failures"][0]["id"] == design.id
    wrong = _review(root, "wrong.md", reviewer="coordinator:staff-eng")
    out = rl.judge(ledger, _verdict(ledger, design, status="met", met_by=wrong), repo_root=root)
    assert not out["pass"]


def test_met_without_repo_root_fails(run) -> None:
    root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="met", met_by=_review(root)))
    assert not out["pass"]


def test_not_met_marked_non_essential_still_fails(run) -> None:
    _root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="not_met", essential=False))
    assert not out["pass"] and out["failures"][0]["reason"].startswith(rl.NOT_MET_NO_REMAINING_REASON)


def test_post_commit_cannot_meet_a_design_row(run) -> None:
    _root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="not_met", remaining=["commit"]))
    assert not out["pass"]


def test_not_met_withheld_by_gated_chunk_passes_open(run) -> None:
    _root, ledger, design, _ = run
    out = rl.judge(ledger, _verdict(ledger, design, status="not_met", withheld_by="G1"), gated=["G1"])
    assert out["pass"] and out["open"] == [{"id": design.id, "reason": "withheld_by G1"}]


def test_render_labels_design_row_by_origin(run) -> None:
    _root, ledger, design, _ = run
    assert f"## {design.id} (design registry)" in rl.render(ledger, RUN)


def test_judge_wave_review_and_noted_path_meet_a_design_row(run) -> None:
    root, ledger, design, _ = run
    (root / "wave.md").write_text(f"Board: {BOARD}\n{_shot(root)}", encoding="utf-8")
    wave = [{"agent_type": "coordinator:senior-front-end", "sidecar_path": "wave.md", "verdict": "APPROVED"}]
    assert rl.judge(ledger, _verdict(ledger, design, status="met"), repo_root=root, wave_reviews=wave)["pass"]
    bad = [{**wave[0], "verdict": "REJECTED"}]
    assert not rl.judge(ledger, _verdict(ledger, design, status="met"), repo_root=root, wave_reviews=bad)["pass"]
    noted = _review(root)
    assert rl.judge(ledger, _verdict(ledger, design, status="met"), repo_root=root, noted_paths=[noted])["pass"]
    assert not rl.judge(ledger, _verdict(ledger, design, status="met"), repo_root=root)["pass"]


def test_ledger_gate_supplies_root_and_plan_text(run) -> None:
    root, ledger, design, _ = run
    run_dir = root / RECORD_DIR_ROOT / RUN
    bad = _ledger_gate(root, run_dir, _verdict(ledger, design, status="met"))[0]
    assert bad is not None and bad["refused"] == "ledger-unmet"
    (root / "ratify.md").write_text("PM ratified\n", encoding="utf-8")
    plan = "```yaml design-deviation\n- entry: settings\n  ratified_by: ratify.md\n```\n"
    ok = _ledger_gate(
        root, run_dir, _verdict(ledger, design, status="met", met_by="ratify.md"), plan_text=plan
    )[0]
    assert ok is None
