"""A refire through the engine-ask submit hook that mints a new run id after a revise carries the predecessor's
accept_partial ruling and live notes, so the ruled row is not re-dispatched and its dependent starts."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import emit, halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_accept_partial
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    REL,
    WARP,
    _halt,
    composed,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_revise_accept_partial_releases_dependents import _go
from coordinator_core.ops.tests.test_engine_ask_submit_revise_refire_same_run_id_e2e import (  # noqa: F401
    _submit_sizing as _e2e_submit,
    root,
    stubs,
)
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
BASE = "a" * 40
RULING = {"chunk": "X", "reason": "the EM ruled X good enough"}
NOTE = "EM ruling: X is accepted, release its dependents"


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch, repo):  # noqa: F811
    fired: list = []
    for name in ("COORDINATOR_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    for name in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {"CLAUDECODE": "1"}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, cwd: fired.append(params) or {"fire_id": "f1", "run_id": params.get("run_id")})
    return fired


def _submit(root: Path, **extra) -> dict:
    params = {"sizing": REL, "session_id": SESSION, "caller": "claude-em", "cwd": str(root), "executor": "headless",
              "writes": ["pkg/a.py"], **extra}
    return op._engine_ask_submit(params, root)


def _revised_halt(root: Path) -> None:
    _halt(root, WARP, BASE)
    reply = rl._handler({"run_id": WARP, "accept_partial": [RULING], "note": NOTE}, repo_root=root)
    assert reply.get("ok") is True, reply
    assert halted_run.mark_resumed(record_dir(root, WARP))
    assert halted_run._read(record_dir(root, WARP))["status"] == halted_run.STATUS_RESUMED


def _dirs(root: Path) -> set[str]:
    base = root / RECORD_DIR_ROOT
    return {p.name for p in base.iterdir()} if base.is_dir() else set()


def _assert_carried(root: Path, run_b: str) -> None:
    assert run_b != WARP
    assert rl.read_run(rl.run_dir(root, run_b))[rl.RESUMED_FROM_FIELD] == WARP
    assert "X" in run_accept_partial.read([record_dir(root, run_b)])
    assert "X" in emit._accepted_seed(None, root, run_b)
    assert any(e["note"] == NOTE for e in rl.carried_notes(root, run_b))
    out = _go(emit._accepted_seed(None, root, run_b), "PARTIAL: half done")
    assert "Y" in out["calls"] and "Y" not in out["heldBy"]


def test_a_fresh_refire_after_a_revise_re_arm_carries_the_ruling_into_the_new_run(repo, gates, composed):  # noqa: F811
    _revised_halt(repo)
    before = _dirs(repo)
    reply = _submit(repo, fresh=True)
    assert "refused" not in reply, reply
    minted = _dirs(repo) - before
    assert len(minted) == 1
    _assert_carried(repo, reply["run_id"])


def test_a_plain_refire_after_a_revise_resumes_in_place_with_the_ruling(root, stubs):  # noqa: F811
    from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID

    _, minted, _ = stubs
    reply = rl._handler({"run_id": HALTED_ID, "accept_partial": [RULING], "note": NOTE}, repo_root=root)
    assert reply.get("ok") is True, reply
    before = _dirs(root)
    reply = _e2e_submit(root)
    assert "refused" not in reply, reply
    assert reply["run_id"] == HALTED_ID and minted == []
    assert _dirs(root) == before
    assert run_accept_partial.read([record_dir(root, HALTED_ID)]) == {"X": RULING["reason"]}


def test_the_new_run_drops_a_retracted_note(repo, gates, composed):  # noqa: F811
    _revised_halt(repo)
    gone = "obsolete note"
    assert rl._handler({"run_id": WARP, "note": gone}, repo_root=repo).get("ok") is True
    notes = [e for e in rl.carried_notes(repo, WARP) if e["note"] == gone]
    assert notes
    from coordinator_core.ops.dispatch_emit import run_notes

    with (rl.run_dir(repo, WARP) / rl.NOTES_FILE).open("ab") as fh:
        fh.write(run_notes.retraction_line(notes[0]["id"], "applied", "2026-12-11T00:00:00Z", "em"))
    reply = _submit(repo, fresh=True)
    live = {e["note"] for e in rl.carried_notes(repo, reply["run_id"]) if e["retracted"] is None}
    assert NOTE in live and gone not in live


def test_the_row_helper_still_holds_an_unruled_partial_in_the_new_run(repo, gates, composed):  # noqa: F811
    _revised_halt(repo)
    reply = _submit(repo, fresh=True)
    seed = emit._accepted_seed(None, repo, reply["run_id"])
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    assert "W" not in seed
    out = _go(seed, "PARTIAL: half done", w_reply="PARTIAL: other")
    assert "Z" not in out["calls"] and out["heldBy"] == {"Z": "W"}
