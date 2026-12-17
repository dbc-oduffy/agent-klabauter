"""A halted run holding a stop-after marker (itself or via a predecessor) advertises and submits with stop_after=plan."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import engine_ask_submit
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import halted_run

SIZING = "state/sizings/2026-12/2026-12-15-witness.yaml"


def _run(root: Path, rid: str, *, marker: bool = False, **links: str) -> Path:
    d = ac.record_dir(root, rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(links), encoding="utf-8")
    if marker:
        (d / ac.STOP_AFTER_FILE).write_text(
            json.dumps({"stop_after": "plan", "from": "dispatch.emit"}), encoding="utf-8"
        )
    return d


def _halt(d: Path, halted: str = "rag_corpus_down") -> dict:
    halted_run.write_halt_marker(d, halted=halted, sizing_rel=SIZING)
    return json.loads((d / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def test_own_marker_stamps_the_advertised_refire(tmp_path: Path) -> None:
    next_action = _halt(_run(tmp_path, "ask-own", marker=True))["next_action"]
    assert next_action["stop_after"] == "plan"
    assert '"stop_after": "plan"' in next_action["call"]


def test_predecessor_marker_stamps_the_advertised_refire(tmp_path: Path) -> None:
    _run(tmp_path, "ask-parent", marker=True)
    next_action = _halt(_run(tmp_path, "ask-child", resumes_ask="ask-parent"))["next_action"]
    assert next_action["stop_after"] == "plan"
    assert '"stop_after": "plan"' in next_action["call"]


def test_no_marker_leaves_the_refire_unstamped(tmp_path: Path) -> None:
    next_action = _halt(_run(tmp_path, "ask-plain"))["next_action"]
    assert "stop_after" not in next_action
    assert "stop_after" not in next_action["call"]


def test_a_parked_halt_is_not_stamped(tmp_path: Path) -> None:
    d = _run(tmp_path, "ask-parked", marker=True)
    marker = _halt(d, halted=ac.HALT_PARKED)
    assert "stop_after" not in (marker.get("next_action") or {})


def test_named_effective_stop_after_walks_the_lineage_and_the_call_value_wins(tmp_path: Path) -> None:
    _run(tmp_path, "ask-parent", marker=True)
    child = _run(tmp_path, "ask-child", resumes_ask="ask-parent")
    plain = _run(tmp_path, "ask-plain")
    assert halted_run.named_effective_stop_after(child, None) == "plan"
    assert halted_run.named_effective_stop_after(child, "") == "plan"
    assert halted_run.named_effective_stop_after(child, "execute") == "execute"
    assert halted_run.named_effective_stop_after(plain, None) is None


@pytest.mark.parametrize("marker_on_predecessor", [False, True])
def test_resume_preflight_receipt_carries_the_lineage_stop_after(tmp_path: Path, monkeypatch, marker_on_predecessor: bool) -> None:
    if marker_on_predecessor:
        _run(tmp_path, "ask-parent", marker=True)
        run = _run(tmp_path, "ask-child", resumes_ask="ask-parent")
    else:
        run = _run(tmp_path, "ask-child", marker=True)
    _halt(run)
    monkeypatch.setattr(halted_run, "ran_under_engine", lambda rd: None)
    params = {"resume_run_id": "ask-child", "cwd": str(tmp_path)}
    refusal, receipt = engine_ask_submit._named_resume_preflight(params, None)
    assert refusal is None and receipt["stop_after"] == "plan"
    _, cleared = engine_ask_submit._named_resume_preflight({**params, "stop_after": "execute"}, None)
    assert cleared["stop_after"] == "execute"


def test_resume_preflight_receipt_has_no_stop_after_without_a_marker(tmp_path: Path, monkeypatch) -> None:
    _halt(_run(tmp_path, "ask-plain"))
    monkeypatch.setattr(halted_run, "ran_under_engine", lambda rd: None)
    refusal, receipt = engine_ask_submit._named_resume_preflight({"resume_run_id": "ask-plain", "cwd": str(tmp_path)}, None)
    assert refusal is None and "stop_after" not in receipt


def test_sizing_only_refire_keeps_the_halted_runs_stop_after(tmp_path: Path, monkeypatch) -> None:
    _run(tmp_path, "ask-parent", marker=True)
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda root, sizing, **kw: "ask-child")
    _run(tmp_path, "ask-child", resumes_ask="ask-parent")
    params = {"sizing": SIZING, "cwd": str(tmp_path)}
    assert engine_ask_submit._named_resume_preflight(params, None) == (None, {"stop_after": "plan"})
    assert engine_ask_submit._named_resume_preflight({**params, "stop_after": "execute"}, None) == (None, {})
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda root, sizing, **kw: None)
    assert engine_ask_submit._named_resume_preflight(params, None) == (None, {})
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda root, sizing, **kw: "ask-plain")
    _run(tmp_path, "ask-plain")
    assert engine_ask_submit._named_resume_preflight(params, None) == (None, {})
