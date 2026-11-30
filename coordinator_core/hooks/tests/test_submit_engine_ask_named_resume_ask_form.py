"""An ask-form submit (no `sizing`) naming a halted run in `args.resume_run_id` resumes that run or is
refused naming the id; it never mints a run beside it. The sizing-form submit naming the same run is a guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (
    HALTED_ID, SIZING_REL, _hso, _repo, seams,  # noqa: F401 (seams is a fixture)
)
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

ASK = "continue the named halted run from where it stopped"
OLD, NEW = "a" * 40, "b" * 40
UNKNOWN_ID = "warp-2026-10-29-resume-fixture-20261029T020202-def456"
NON_PREFIXED_ID = "pipeline-research-resume-fixture-20261029T030303-fed654"


def _ask_payload(root: Path, resume_run_id: object = HALTED_ID, **args) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1", "tool_use_id": "toolu_x",
        "tool_input": {
            "name": mod.SUBMIT_WORKFLOW_NAME,
            "args": {"ask": ASK, "source": "relayed", "resume_run_id": resume_run_id, **args},
        },
    }


def _sizing_payload(root: Path, **args) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1", "tool_use_id": "toolu_x",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING_REL, "resume_run_id": HALTED_ID, **args}},
    }


def _record_dirs(root: Path) -> set[str]:
    base = root / RECORD_DIR_ROOT
    return {p.name for p in base.iterdir()} if base.is_dir() else set()


def _stamp(root: Path, run_id: str, engine: str) -> None:
    marker = root / RECORD_DIR_ROOT / run_id / "halted.json"
    record = json.loads(marker.read_text(encoding="utf-8"))
    marker.write_text(json.dumps({**record, "engine_sha": engine}), encoding="utf-8")


def _status(root: Path, run_id: str = HALTED_ID) -> str:
    return json.loads((root / RECORD_DIR_ROOT / run_id / "halted.json").read_text(encoding="utf-8"))["status"]


@pytest.fixture
def minting(seams):
    """The plain emit as R1 saw it: a submit that reaches it mints a fresh `ask-` run dir."""
    spawned, emitted, _ = seams

    def emit(params, root):
        emitted.append(params)
        (root / RECORD_DIR_ROOT / "ask-20261129T043057-888e1b").mkdir(parents=True, exist_ok=True)
        return {"path": str(root / "emitted.js"), "run_id": "ask-20261129T043057-888e1b", "fire_args": {}}

    return spawned, emitted, emit


def _replies_with_the_named_run(env: dict) -> bool:
    out = _hso(env)
    if out.get("permissionDecision") != "allow":
        return False
    script = Path(out["updatedInput"]["scriptPath"])
    text = script.read_text(encoding="utf-8") if script.is_file() else ""
    return HALTED_ID in out.get("additionalContext", "") or HALTED_ID in text


def test_an_ask_form_submit_naming_a_halted_run_resumes_it_and_mints_nothing(tmp_path: Path, minting) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    before = _record_dirs(root)
    env = mod.evaluate(_ask_payload(root), emit=emit)
    assert _replies_with_the_named_run(env), _hso(env)
    assert emitted == []
    assert _record_dirs(root) == before


def test_an_unknown_run_id_is_refused_naming_it(tmp_path: Path, minting) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    before = _record_dirs(root)
    out = _hso(mod.evaluate(_ask_payload(root, UNKNOWN_ID), emit=emit))
    assert out["permissionDecision"] == "deny"
    assert UNKNOWN_ID in out["permissionDecisionReason"]
    assert emitted == []
    assert _record_dirs(root) == before


def test_an_id_failing_the_run_prefix_check_is_refused_naming_it_and_no_marker_is_read(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path, halted_id=NON_PREFIXED_ID)
    before = _record_dirs(root)
    read: list = []
    for owner, attr in ((halted_run, "read_strict_run"), (halted_run, "read_strict"), (mod, "read_strict_run")):
        real = getattr(owner, attr, None)
        if real is not None:
            monkeypatch.setattr(owner, attr, lambda *a, _real=real, **k: read.append(a) or _real(*a, **k))
    out = _hso(mod.evaluate(_ask_payload(root, NON_PREFIXED_ID), emit=emit))
    assert out["permissionDecision"] == "deny"
    assert NON_PREFIXED_ID in out["permissionDecisionReason"]
    assert emitted == [] and read == []
    assert _record_dirs(root) == before


def test_a_differing_engine_stamp_is_refused_naming_the_id_and_resume_in_place(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    _stamp(root, HALTED_ID, OLD)
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    before = _record_dirs(root)
    out = _hso(mod.evaluate(_ask_payload(root), emit=emit))
    assert out["permissionDecision"] == "deny"
    assert HALTED_ID in out["permissionDecisionReason"] and "resume_in_place" in out["permissionDecisionReason"]
    assert emitted == []
    assert _status(root) == "halted"
    assert _record_dirs(root) == before


def test_the_same_differing_stamp_call_resumes_in_place_when_asked(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    _stamp(root, HALTED_ID, OLD)
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    before = _record_dirs(root)
    env = mod.evaluate(_ask_payload(root, resume_in_place=True), emit=emit)
    assert _replies_with_the_named_run(env), _hso(env)
    assert emitted == []
    assert _status(root) == "halted"
    assert _record_dirs(root) == before


def test_a_live_run_holding_the_same_ask_text_does_not_outrank_the_named_run(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import warp_live

    _, emitted, emit = minting
    root = _repo(tmp_path)
    monkeypatch.setattr(warp_live, "run_for_ask", lambda *a, **k: ("live", "ask-20261129T000000-aaaaaa", None))
    env = mod.evaluate(_ask_payload(root), emit=emit)
    assert _replies_with_the_named_run(env), _hso(env)
    assert "ask-20261129T000000-aaaaaa" not in json.dumps(env)
    assert emitted == []


def test_the_submitted_ask_text_is_persisted_on_the_resumed_run(tmp_path: Path, minting) -> None:
    _, _, emit = minting
    root = _repo(tmp_path)
    env = mod.evaluate(_ask_payload(root), emit=emit)
    assert _replies_with_the_named_run(env), _hso(env)
    notes = rl.run_dir(root, HALTED_ID) / rl.NOTES_FILE
    assert notes.is_file() and ASK in notes.read_text(encoding="utf-8")


def test_two_or_more_asks_with_a_resume_run_id_are_refused_naming_the_id(tmp_path: Path, minting) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    fanned: list = []

    def fanout(params, repo_root):
        fanned.append(params)
        return {"error": "the fan-out ran"}

    payload = _ask_payload(root)
    args = payload["tool_input"]["args"]
    del args["ask"], args["source"]
    args["asks"] = [{"ask": "first job", "label": "job-1"}, {"ask": "second job", "label": "job-2"}]
    out = _hso(mod.evaluate(payload, emit=emit, fanout=fanout))
    assert out["permissionDecision"] == "deny"
    assert HALTED_ID in out["permissionDecisionReason"]
    assert fanned == [] and emitted == []


def test_a_sizing_form_submit_naming_the_halted_run_resumes_it_on_the_same_stamp(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, emitted, emit = minting
    root = _repo(tmp_path)
    _stamp(root, HALTED_ID, OLD)
    monkeypatch.setattr(hrr, "engine_sha", lambda: OLD)
    before = _record_dirs(root)
    env = mod.evaluate(_sizing_payload(root), emit=emit)
    assert _replies_with_the_named_run(env), _hso(env)
    assert emitted == []
    assert _record_dirs(root) == before
