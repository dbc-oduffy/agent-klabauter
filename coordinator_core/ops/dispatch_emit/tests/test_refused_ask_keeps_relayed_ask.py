"""A dispatch.emit ask refused by the rulings gate keeps its relayed-ask.md and writes `ruling_locations` into halted.json.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_refused_ask_keeps_relayed_ask.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_brief, ask_compose, halted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

RULING_ID = "2026-12-04-extraction-300s-is-a-target-not-a-ceiling"
RESTATEMENT = "Extraction wall time must stay under 120s."
PASSING = "Scoring overhead stays under 40s per query."
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    ruling = Ruling(
        id=RULING_ID,
        pm_turn="docs/decisions/2026-12-04-extraction-300s-is-a-target-not-a-ceiling.md 2026-12-04",
        scope=("extraction",),
        text="Extraction wall time stays under 300s for a pico-slice as the target.",
        recorded="2026-12-04",
    )
    assert store.append(tmp_path, ruling)["applied"] == [RULING_ID]
    return tmp_path


def _run_dirs(repo: Path) -> list[Path]:
    root = repo / RECORD_DIR_ROOT
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def test_refused_ask_keeps_relayed_ask_and_ruling_locations(repo, monkeypatch):
    real_load = ask_brief.load_em_brief
    paused: dict = {}

    def pausing_load(root, **kwargs):
        (run_dir,) = _run_dirs(root)
        paused["files"] = sorted(p.name for p in run_dir.iterdir())
        paused["ask"] = (run_dir / "relayed-ask.md").read_bytes()
        paused["holder_source"] = op._holder_source(root, run_dir.name)
        return real_load(root, **kwargs)

    monkeypatch.setattr(ask_brief, "load_em_brief", pausing_load)
    with pytest.raises(SizingFireRefused) as caught:
        op._dispatch_emit({"ask": f"Fix the extractor.\n{PASSING}", "ask_brief": RESTATEMENT}, repo_root=repo)

    assert paused["files"] == ["relayed-ask.md"]
    assert paused["ask"] == f"Fix the extractor.\n{PASSING}".encode("utf-8")
    assert paused["holder_source"] == "relayed"

    (run_dir,) = _run_dirs(repo)
    kept = (run_dir / "relayed-ask.md").read_text(encoding="utf-8")
    assert kept.startswith(f"Fix the extractor.\n{PASSING}")
    assert "## Composed EM brief" in kept and kept.rstrip().endswith(RESTATEMENT)

    halted = json.loads((run_dir / "halted.json").read_text(encoding="utf-8"))
    assert halted["halted"] == "run_failed"
    assert caught.value.locations and halted["ruling_locations"] == caught.value.locations
    assert halted["ruling_locations"][0]["ruling"] == RULING_ID
    assert halted["ruling_locations"][0]["sentence"] == RESTATEMENT
    assert RULING_ID in halted["reason"]


def test_a_passing_ask_rewrites_the_same_bytes_and_records_no_halt(repo):
    ask = f"Fix the extractor.\n{PASSING}"
    out = op._dispatch_emit({"ask": ask, "ask_brief": PASSING}, repo_root=repo)
    assert not out.get("error")
    (run_dir,) = _run_dirs(repo)
    assert (run_dir / "relayed-ask.md").read_bytes() == ask.encode("utf-8")
    assert not (run_dir / "halted.json").exists()


def test_a_pm_sourced_ask_is_kept_as_ask_md_never_relayed_ask(repo):
    written = op._write_ask_record(repo, "ask-20261209T000000-bbbbbb", "pm", "Fix it.")
    assert written is not None and written.name == "ask.md"
    assert not (written.parent / "relayed-ask.md").exists()
    assert op._holder_source(repo, "ask-20261209T000000-bbbbbb") == "pm"
    assert op._write_ask_record(repo, "ask-20261209T000000-cccccc", "relayed", "") is None


def test_no_state_has_a_halt_without_its_ask(repo):
    with pytest.raises(SizingFireRefused):
        op._dispatch_emit({"ask": "Fix it.", "ask_brief": RESTATEMENT}, repo_root=repo)
    for run_dir in _run_dirs(repo):
        if (run_dir / "halted.json").exists():
            assert (run_dir / "relayed-ask.md").is_file()


def test_other_halt_markers_carry_no_ruling_locations(repo):
    run_dir = repo / RECORD_DIR_ROOT / "ask-20261209T000000-aaaaaa"
    halted_run.write_halt_marker(run_dir, halted="run_failed", sizing_rel=None, reason="boom")
    assert "ruling_locations" not in json.loads((run_dir / "halted.json").read_text(encoding="utf-8"))
