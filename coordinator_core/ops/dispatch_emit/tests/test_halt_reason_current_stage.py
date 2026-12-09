"""A REGISTER-ROWS-UNCLAIMED halt reason is judged against the current staged manifest and plan claims."""

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, REGISTER_ROWS_UNCLAIMED_REFUSAL

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-12-08-foo.yaml"
PLAN = "docs/plans/2026-12/2026-12-08-foo.md"
HALTED = "ledger_rows_unstarted"


def _run_dir(root: Path) -> Path:
    d = root / RECORD_DIR_ROOT / "warp-2026-12-08-foo-20261208T010000-aaaaaa"
    d.mkdir(parents=True)
    return d


def _stage(d: Path, claimed_by_rows: dict) -> str:
    rows = [{"id": rid, "register_rows": regs} for rid, regs in claimed_by_rows.items()]
    raw = (json.dumps({"rows": rows}) + "\n").encode()
    (d / "manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _halt(d: Path, ids: list) -> dict:
    reason = (
        f"{REGISTER_ROWS_UNCLAIMED_REFUSAL}: register row(s) {json.dumps(ids)} still unclaimed: "
        "the re-plan leg added no row; held until the plan names them (refire after editing the plan)"
    )
    path = hr.write_halt_marker(d, halted=HALTED, sizing_rel=SIZING, plan_rel=PLAN, reason=reason, marker_only=True)
    return json.loads(path.read_text())


def test_claimed_rows_are_not_repeated_as_unclaimed(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    sha = _stage(d, {"C6": ["R3", "R4"], "C7": ["R5", "R6", "R7"]})
    rec = _halt(d, ["R3", "R4", "R5", "R6", "R7"])
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL not in rec["reason"]
    assert sorted(rec[hr.HALT_UNCLAIMED_RESOLVED_FIELD]) == ["R3", "R4", "R5", "R6", "R7"]
    assert sha[:12] in rec["reason"]
    assert rec[hr.HALT_JUDGED_MANIFEST_FIELD] == sha


def test_a_row_left_unclaimed_is_still_reported(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    _stage(d, {"C6": ["R3"]})
    rec = _halt(d, ["R3", "R4"])
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL in rec["reason"]
    assert '"R4"' in rec["reason"] or "R4" in rec["reason"]
    assert "R3" not in rec["reason"]
    assert rec[hr.HALT_UNCLAIMED_RESOLVED_FIELD] == ["R3"]


def test_all_rows_unclaimed_keeps_the_reason_and_cites_the_manifest(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    sha = _stage(d, {"C6": []})
    rec = _halt(d, ["R3", "R4"])
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL in rec["reason"]
    assert "R3" in rec["reason"] and "R4" in rec["reason"]
    assert rec[hr.HALT_JUDGED_MANIFEST_FIELD] == sha
    assert hr.HALT_UNCLAIMED_RESOLVED_FIELD not in rec


def test_a_later_rewrite_never_re_emits_the_resolved_reason_from_the_earlier_record(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    _halt(d, ["R3", "R4"])
    assert not (d / "manifest.json").exists()
    earlier = json.loads((d / hr.HALTED_FILE).read_text())
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL in earlier["reason"]
    _stage(d, {"C6": ["R3", "R4"]})
    hr.record_withheld(d, {"a.py": "x"})
    hr.mark_halted(d, SIZING, earlier)
    rec = json.loads((d / hr.HALTED_FILE).read_text())
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL not in rec["reason"]


def test_a_plan_claim_resolves_a_row_the_manifest_does_not_serve(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    plan = tmp_path / PLAN
    plan.parent.mkdir(parents=True)
    plan.write_text(
        f"---\nregister_claims:\n  sizing: {SIZING}\n  rows:\n  - R4\n---\n# plan\n", encoding="utf-8"
    )
    _stage(d, {"C6": ["R3"]})
    rec = _halt(d, ["R3", "R4"])
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL not in rec["reason"]


def test_a_run_with_no_staged_manifest_is_left_as_reasoned(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    rec = _halt(d, ["R3"])
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL in rec["reason"]
    assert hr.HALT_JUDGED_MANIFEST_FIELD not in rec


def test_another_halt_reason_is_untouched(tmp_path: Path) -> None:
    d = _run_dir(tmp_path)
    _stage(d, {"C6": ["R3"]})
    path = hr.write_halt_marker(d, halted=HALTED, sizing_rel=SIZING, reason="something else R3", marker_only=True)
    rec = json.loads(path.read_text())
    assert rec["reason"] == "something else R3"
    assert hr.HALT_JUDGED_MANIFEST_FIELD not in rec
