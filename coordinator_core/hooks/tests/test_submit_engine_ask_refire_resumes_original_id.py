"""A sizing refire after an abandoned successor resumes the original run id and discloses the successor; a deferred-reap id is refused for reuse; a successor's ledger is carried over or disclosed as not carried."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _hso, _payload, _repo
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import minted_run, run_lineage
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

SIZING_REL = "state/sizings/2026-12-08-lineage.yaml"
ORIGINAL = "warp-2026-12-08-lineage-20261208T100000-9e891e"
SUCCESSOR = "warp-2026-12-08-lineage-20261208T110000-17716f"
ENGINE = "a" * 40


def _put(path: Path, doc) -> None:
    path.write_text(json.dumps(doc), encoding="utf-8")


def _world(tmp_path: Path) -> Path:
    root = _repo(tmp_path)
    (root / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "interaction_mode": "pm", "deliverable_id": "dlv-lineage-9e891e",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-08", "mode": "pm"}},
    }
    (root / SIZING_REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    orig = root / RECORD_DIR_ROOT / ORIGINAL
    orig.mkdir(parents=True)
    _put(orig / "halted.json", {"status": "halted", "halted": "commit", "sizing_rel": SIZING_REL, "engine_sha": ENGINE})
    _put(orig / "run-stage.json", {"stage": "commit"})
    succ = root / RECORD_DIR_ROOT / SUCCESSOR
    succ.mkdir(parents=True)
    _put(succ / "halted.json", {"status": "halted", "halted": "abandoned", "sizing_rel": SIZING_REL, "engine_sha": ENGINE})
    _put(succ / "run-stage.json", {"stage": "minted"})
    return root


def test_the_lineage_reader_names_the_original_and_its_abandoned_successor(tmp_path):
    root = _world(tmp_path)
    assert run_lineage.abandoned_successor_original(root, SIZING_REL) == (ORIGINAL, (SUCCESSOR,))
    assert run_lineage.abandoned_successor_original(root, "state/sizings/other.yaml") is None


def test_a_refire_after_an_abandoned_successor_resumes_the_original_id(tmp_path, monkeypatch):
    root = _world(tmp_path)
    monkeypatch.setattr(hrr, "engine_sha", lambda: ENGINE)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: True)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=emit)
    assert _hso(out)["permissionDecision"] == "allow"
    text = json.dumps(out)
    assert f"Lineage: resumed the original run {ORIGINAL}" in text
    assert SUCCESSOR in text and "was not reused" in text
    assert emit.calls == []


def test_a_deferred_reap_id_refuses_the_refire_naming_the_remedy(tmp_path, monkeypatch):
    root = _world(tmp_path)
    marker = root / RECORD_DIR_ROOT / SUCCESSOR / minted_run.DEFERRED_MARKER
    _put(marker, {"run_id": SUCCESSOR, "witness": "live-workflow", "sizing_rel": SIZING_REL})
    monkeypatch.setattr(minted_run, "_stage_live", lambda r, run_id: True)
    emit = _Emit()
    out = mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=emit)
    assert _hso(out)["permissionDecision"] == "deny"
    reason = _hso(out)["permissionDecisionReason"]
    assert SUCCESSOR in reason and "deferred" in reason and "abandon" in reason
    assert emit.calls == []

    monkeypatch.setattr(minted_run, "_stage_live", lambda r, run_id: False)
    again = mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=_Emit())
    assert "deferred" not in (_hso(again).get("permissionDecisionReason") or "")


def test_the_carry_over_applies_the_predecessor_ledger_or_says_why_not(tmp_path):
    root = _world(tmp_path)
    orig = root / RECORD_DIR_ROOT / ORIGINAL
    succ = root / RECORD_DIR_ROOT / SUCCESSOR
    (orig / "credit.jsonl").write_text('{"credit": [{"chunk": "C1", "evidence": "e"}], "at": "t"}\n', encoding="utf-8")
    (orig / "order.jsonl").write_text('{"order": ["C2"], "at": "t"}\n', encoding="utf-8")
    carried = run_lineage.carry_over(root, ORIGINAL, SUCCESSOR)
    assert carried["carried"] is True and {"credit.jsonl", "order.jsonl"} <= set(carried["copied"])
    assert (succ / "order.jsonl").read_text(encoding="utf-8") == (orig / "order.jsonl").read_text(encoding="utf-8")

    bare = run_lineage.carry_over(root, SUCCESSOR, ORIGINAL)
    assert bare["carried"] is False or bare["copied"] == []
    missing = run_lineage.carry_over(root, "warp-2026-12-08-lineage-20261208T090000-000000", SUCCESSOR)
    assert missing["carried"] is False and "no run record dir" in missing["reason"]


def test_a_revise_note_on_the_predecessor_survives_into_the_successor(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = _world(tmp_path)
    orig = root / RECORD_DIR_ROOT / ORIGINAL
    succ = root / RECORD_DIR_ROOT / SUCCESSOR
    (orig / rl.NOTES_FILE).write_text(
        json.dumps({"note": "keep the revised order rows", "at": "2026-12-09T00:00:00Z"}) + "\n", encoding="utf-8"
    )
    carried = run_lineage.carry_over(root, ORIGINAL, SUCCESSOR)
    assert carried["carried"] is True
    assert "keep the revised order rows" in rl.read_notes(succ)


def test_a_halted_run_past_minted_resumes_through_the_launcher_never_the_minted_start(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_pauses

    root = _world(tmp_path)
    script = root / "state" / "warp" / ORIGINAL / "resume-script.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// resume\n", encoding="utf-8")
    seen = []

    def resume(params, repo):
        seen.append(params["run_id"])
        return {"exit_code": 0, "script_path": str(script), "fire_args": {"runToken": "tok"}}

    monkeypatch.setattr(halt_pauses, "resume_paused", resume)
    monkeypatch.setattr(mod, "_write_minted_start_script", lambda r, ids: pytest.fail("minted start path used"))
    out = mod._minted_start_envelope(root, [ORIGINAL, "warp-2026-12-08-other-20261208T120000-aaaaaa"], time.monotonic() + 5)
    updated = _hso(out)["updatedInput"]
    assert seen == [ORIGINAL]
    assert updated["scriptPath"] == str(script) and updated["args"] == {"runToken": "tok"}
