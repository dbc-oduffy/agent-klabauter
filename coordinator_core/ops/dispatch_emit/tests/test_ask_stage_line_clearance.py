"""dispatch.ask_stage keys an APM line clearance to the judged text hash; the rulings gate does not flag the f12104 plan lines."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from coordinator_core.ops import apm_consult
from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import build_size_l_plan, isolate_launch_dirs
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_ruling_hash_replan import _CLEAN, _FENCE, _set_row_body
from coordinator_core.ops.rulings import gate
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_FIXTURE = Path(__file__).parents[3] / "rulings" / "tests" / "fixtures" / "f12104_bash_spawn_advisory_plan.md"
_K1_LINE = "K1 GoalNet clean-room vendor snapshots: re-confirm the layout with the PM first."
_SHA_IN_ERROR = re.compile(r"text_sha256: ([0-9a-f]{64})")


@pytest.fixture
def staged_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str]:
    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    root, plan_rel, run_id = build_size_l_plan(root, rows=2, live_tokens=0)
    assert store.append(root, _CLEAN).get("applied") == [_CLEAN.id]
    return root, plan_rel, run_id


def _stage(root: Path, plan_rel: str, run_id: str) -> dict:
    return ask_stage._handler({"run_id": run_id, "plan_path": plan_rel}, repo_root=root)


def _record_clearance(root: Path, sha: str, ruling: str) -> None:
    request = {
        "consult_id": "apm-0123456789ab",
        "question": "does this line rewrite the ruling?",
        "family": "claude",
        "clears": [{"text_sha256": sha, "ruling": ruling}],
    }
    value = {"verdict": "it does not", "rationale": "because", "does_not_rewrite": True}
    apm_consult._write_ruling(root, request, "m", value)


def _insert_above_body(root: Path, plan_rel: str, line_count: int) -> None:
    """Move the C1 body sentence down by `line_count` blank-separated lines, inside the row body."""
    path = root / plan_rel
    head, rest = path.read_text(encoding="utf-8").split(_FENCE, 1)
    spine_text, tail = rest.split("```\n", 1)
    marker = "    " + _K1_LINE
    assert marker in spine_text
    filler = "".join(f"    Filler line {n}.\n\n" for n in range(line_count))
    path.write_text(
        head + _FENCE + spine_text.replace(marker, filler + marker, 1) + "```\n" + tail, encoding="utf-8", newline="\n"
    )


def test_a_cleared_k_rewrite_row_stays_cleared_when_its_sentence_moves_n_lines(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    _set_row_body(root, plan_rel, "C1", _K1_LINE)
    refused = _stage(root, plan_rel, run_id)
    assert "k_decision_rewrite" in refused["error"], refused
    found = _SHA_IN_ERROR.search(refused["error"])
    assert found is not None, refused["error"]

    _record_clearance(root, found.group(1), _CLEAN.id)
    cleared = _stage(root, plan_rel, run_id)
    assert "manifest_handle" in cleared, cleared

    _insert_above_body(root, plan_rel, 7)
    moved = _stage(root, plan_rel, run_id)
    assert "manifest_handle" in moved, moved


def test_an_uncleared_k_rewrite_row_is_still_refused_after_the_sentence_moves(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    _set_row_body(root, plan_rel, "C1", _K1_LINE)
    assert "k_decision_rewrite" in _stage(root, plan_rel, run_id)["error"]
    _insert_above_body(root, plan_rel, 7)
    assert "k_decision_rewrite" in _stage(root, plan_rel, run_id)["error"]


def test_a_cleared_row_sentence_that_is_reworded_is_refused_again(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    _set_row_body(root, plan_rel, "C1", _K1_LINE)
    found = _SHA_IN_ERROR.search(_stage(root, plan_rel, run_id)["error"])
    assert found is not None
    _record_clearance(root, found.group(1), _CLEAN.id)
    _set_row_body(root, plan_rel, "C1", _K1_LINE.replace("the layout", "the naming"))
    assert "k_decision_rewrite" in _stage(root, plan_rel, run_id)["error"]


def test_a_plan_scoped_clear_survives_rewording_through_ask_stage(staged_repo) -> None:
    root, plan_rel, run_id = staged_repo
    _set_row_body(root, plan_rel, "C1", _K1_LINE)
    refused = _stage(root, plan_rel, run_id)
    found = _SHA_IN_ERROR.search(refused["error"])
    assert "k_decision_rewrite" in refused["error"] and found is not None, refused

    request = {
        "consult_id": "apm-0123456789ab", "question": "does this plan rewrite the ruling?", "family": "claude",
        "clears": [{"text_sha256": found.group(1), "ruling": _CLEAN.id, "plan": plan_rel}],
    }
    apm_consult._write_ruling(root, request, "m", {"verdict": "no", "rationale": "r", "does_not_rewrite": True})
    _set_row_body(root, plan_rel, "C1", _K1_LINE.replace("the layout", "the naming"))
    reworded = _stage(root, plan_rel, run_id)
    assert "manifest_handle" in reworded, reworded


def test_the_rulings_gate_flags_no_f12104_plan_line_at_140_or_142(tmp_path: Path) -> None:
    from coordinator_core.rulings.tests.test_citation_false_positives import T14, T14_ID, T16, T16_ID

    root = tmp_path / "repo"
    plan = root / "docs" / "plans" / "f12104.md"
    plan.parent.mkdir(parents=True)
    (root / ".git").mkdir()
    shutil.copy2(_FIXTURE, plan)
    for rid, text in ((T16_ID, T16), (T14_ID, T14)):
        ruling = Ruling(id=rid, pm_turn="state/sizings/s.yaml R1", scope=("bash", "advisory"), text=text, recorded="2026-12-11")
        assert store.append(root, ruling).get("applied") == [rid]
    reply = gate._handler({"path": "docs/plans/f12104.md"}, repo_root=root)
    assert [d for d in reply.get("citation_defects", []) if d["line"] in (140, 141, 142)] == [], reply
