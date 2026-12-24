"""engine_ask.submit with ask text plus `resume_run_id` naming a halted run resumes that run through the op's
real gates at default arguments (`fire` unset); an unknown or non-run id is refused naming it. No run is minted."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID, PLAN_REL, SIZING_REL, _repo as _halted_repo
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_stop_after_marker
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
ASK = "continue the named halted run from where it stopped"
UNKNOWN_ID = "warp-2026-10-29-resume-fixture-20261029T020202-def456"
NON_RUN_ID = "pipeline-research-resume-fixture-20261029T030303-fed654"
MINTED_ID = "ask-20261129T043057-888e1b"


@pytest.fixture(autouse=True)
def _no_ambient_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launching session's own id never stands in as the resuming EM."""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch):
    """Gates as an EM caller sees them; a minting emit and the fire call are recorded, never run."""
    fired: list = []
    minted: list = []

    def mint(params, root):
        minted.append(params)
        (Path(root) / RECORD_DIR_ROOT / MINTED_ID).mkdir(parents=True, exist_ok=True)
        return {"path": str(Path(root) / "emitted.js"), "run_id": MINTED_ID, "fire_args": {}}

    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(
        SESSION, "em", {"COORDINATOR_AGENT_VENDOR": "claude"},
    ))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(hook, "_default_emit", mint)
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, cwd: fired.append(params) or {"fire_id": "f1", "run_id": params.get("run_id")})
    return fired, minted


def _submit(root: Path, resume_run_id: str, **extra) -> dict:
    params = {
        "ask": ASK, "ask_source": "relayed", "session_id": SESSION, "caller": "claude-em", "cwd": str(root),
        "resume_run_id": resume_run_id, "executor": "headless", **extra,
    }
    return op._engine_ask_submit(params, root)


def _repo(tmp_path: Path, **kwargs) -> Path:
    root = _halted_repo(tmp_path, **kwargs)
    directory = root / RECORD_DIR_ROOT / kwargs.get("halted_id", HALTED_ID)
    if directory.is_dir():
        stage = directory / "run-stage.json"
        prior = json.loads(stage.read_text(encoding="utf-8")) if stage.exists() else {}
        stage.write_text(json.dumps({**prior, "stage": "halted", "session_id": SESSION}), encoding="utf-8")
        from coordinator_core.ops.dispatch_emit import halt_resume_record as resume

        saved = resume.read(directory, 1000)
        if isinstance(saved, dict):
            fingerprint = resume.fingerprint_for_run(root, directory, SIZING_REL, PLAN_REL)
            resume.write(directory, {**saved, "fingerprint": fingerprint})
    return root


def _record_dirs(root: Path) -> set[str]:
    base = root / RECORD_DIR_ROOT
    return {p.name for p in base.iterdir()} if base.is_dir() else set()


def test_ask_form_submit_naming_a_halted_run_resumes_it_and_mints_no_run(tmp_path: Path, stubs) -> None:
    fired, minted = stubs
    root = _repo(tmp_path)
    before = _record_dirs(root)
    reply = _submit(root, HALTED_ID)
    assert "refused" not in reply, reply
    assert reply["run_id"] == HALTED_ID
    assert reply["fire_params"]["run_id"] == HALTED_ID
    assert [f["run_id"] for f in fired] == [HALTED_ID]
    assert minted == []
    assert _record_dirs(root) == before


@pytest.mark.parametrize(("executor", "uncapped"), [("headless", True), ("claude", False)])
def test_a_halted_run_with_no_stored_script_resumes_headless_under_its_own_id_with_no_size_cap(
    tmp_path: Path, stubs, monkeypatch: pytest.MonkeyPatch, executor: str, uncapped: bool
) -> None:
    """The route the over-cap refusal names: the resume script could not be composed for the Workflow tool."""
    fired, _ = stubs
    root = _repo(tmp_path)
    for stored in root.rglob("*.mjs"):
        stored.unlink()
    emits: list = []

    def resume_emit(params, emit_root):
        emits.append(params)
        script = Path(emit_root) / "emitted.js"
        script.write_text("// resume\n", encoding="utf-8")
        return {"path": str(script), "run_id": HALTED_ID, "fire_args": {}}

    monkeypatch.setattr(hook, "_default_emit", resume_emit)
    before = _record_dirs(root)
    reply = _submit(root, HALTED_ID, executor=executor)
    assert "refused" not in reply, reply
    assert reply["run_id"] == HALTED_ID and [f["executor"] for f in fired] == [executor]
    assert [(p["sizing_path"], p.get("headless_runner") is True) for p in emits] == [(SIZING_REL, uncapped)]
    assert _record_dirs(root) == before


OTHER_ENGINE = "f" * 40


def _revised_resumed(root: Path, *, engine: str = OTHER_ENGINE) -> Path:
    """The record shape of a run revised to stop_after=plan after a resume fire: status resumed, another engine's stamp."""
    from coordinator_core.ops.dispatch_emit import halted_run

    rd = root / RECORD_DIR_ROOT / HALTED_ID
    (rd / "requirements.md").write_text("# ledger\n\n## R1\nrow one\n", encoding="utf-8")
    write_stop_after_marker(rd, "plan")
    assert halted_run.mark_revised(rd, "2026-12-13T20:00:00+00:00")
    assert halted_run.mark_resumed(rd)
    path = rd / halted_run.HALTED_FILE
    marker = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**marker, halted_run.HALT_ENGINE_FIELD: engine}), encoding="utf-8")
    return rd


def _snapshot(rd: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in rd.iterdir() if p.is_file()}


def test_revised_resumed_predecessor_binds_in_place_and_echoes_the_receipt_without_minting(
    tmp_path: Path, stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    fired, minted = stubs
    root = _repo(tmp_path)
    rd = _revised_resumed(root)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    resume_emits: list = []

    def resume_emit(params, emit_root):
        resume_emits.append(params)
        script = Path(emit_root) / "emitted.js"
        script.write_text("// resume\n", encoding="utf-8")
        return {"path": str(script), "run_id": HALTED_ID, "fire_args": {}}

    # A revised halt stales the stored script, so the resume recomposes through an emit that names the halted run.
    monkeypatch.setattr(hook, "_default_emit", resume_emit)
    before_dirs, before_files = _record_dirs(root), _snapshot(rd)
    reply = _submit(root, HALTED_ID, resume_in_place=True, stop_after="plan", fire=False)
    assert "refused" not in reply and "minted_run_id" not in reply, reply
    assert reply["resumed_from"] == HALTED_ID and reply["run_id"] == HALTED_ID
    assert reply["stop_after"] == "plan"
    assert reply["sizing_rel"] == SIZING_REL
    assert fired == [] and minted == []
    assert [p["sizing_path"] for p in resume_emits] == [SIZING_REL]
    assert _record_dirs(root) == before_dirs
    assert _snapshot(rd)["requirements.md"] == before_files["requirements.md"]


@pytest.mark.parametrize("case", ["engine-differs-without-in-place", "live-resumer", "no-sizing", "unreadable-marker"])
def test_unbindable_named_predecessor_is_refused_before_any_mint_and_writes_nothing(
    tmp_path: Path, stubs, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    fired, minted = stubs
    root = _repo(tmp_path)
    rd = _revised_resumed(root)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: case == "live-resumer")
    path = rd / halted_run.HALTED_FILE
    if case == "no-sizing":
        marker = json.loads(path.read_text(encoding="utf-8"))
        marker.pop("sizing_rel", None)
        path.write_text(json.dumps(marker), encoding="utf-8")
    elif case == "unreadable-marker":
        path.write_text("{not json", encoding="utf-8")
    before_dirs, before_files = _record_dirs(root), _snapshot(rd)
    reply = _submit(root, HALTED_ID, stop_after="plan", fire=False)
    assert reply.get("refused") == "gate-refused", reply
    assert HALTED_ID in reply["reason"] and "minted_run_id" not in reply
    if case == "engine-differs-without-in-place":
        assert "resume_in_place" in reply["reason"]
    assert fired == [] and minted == []
    assert _record_dirs(root) == before_dirs and _snapshot(rd) == before_files


def test_unknown_run_id_is_refused_naming_it_and_nothing_is_minted_or_fired(tmp_path: Path, stubs) -> None:
    fired, minted = stubs
    root = _repo(tmp_path)
    before = _record_dirs(root)
    reply = _submit(root, UNKNOWN_ID)
    assert reply.get("refused") == "gate-refused", reply
    assert UNKNOWN_ID in reply["reason"]
    assert fired == [] and minted == []
    assert _record_dirs(root) == before


def test_non_run_id_is_refused_naming_it_and_nothing_is_minted(tmp_path: Path, stubs) -> None:
    fired, minted = stubs
    root = _repo(tmp_path, halted_id=NON_RUN_ID)
    before = _record_dirs(root)
    reply = _submit(root, NON_RUN_ID)
    assert reply.get("refused") == "gate-refused", reply
    assert NON_RUN_ID in reply["reason"]
    assert fired == [] and minted == []
    assert _record_dirs(root) == before
