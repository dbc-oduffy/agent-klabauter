"""engine_ask.submit with ask text plus `resume_run_id` naming a halted run resumes that run through the op's
real gates at default arguments (`fire` unset); an unknown or non-run id is refused naming it. No run is minted."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID, _repo
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
ASK = "continue the named halted run from where it stopped"
UNKNOWN_ID = "warp-2026-10-29-resume-fixture-20261029T020202-def456"
NON_RUN_ID = "pipeline-research-resume-fixture-20261029T030303-fed654"
MINTED_ID = "ask-20261129T043057-888e1b"


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch):
    """Gates as an EM caller sees them; a minting emit and the fire call are recorded, never run."""
    fired: list = []
    minted: list = []

    def mint(params, root):
        minted.append(params)
        (Path(root) / RECORD_DIR_ROOT / MINTED_ID).mkdir(parents=True, exist_ok=True)
        return {"path": str(Path(root) / "emitted.js"), "run_id": MINTED_ID, "fire_args": {}}

    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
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
