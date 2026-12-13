"""The refire `workflow.revise stop_after=plan` returns on a halted run, handed to `engine_ask.submit` as a Codex
host runs it (`ask_source=relayed`, an owner session, `fire=false`), binds the named run against an ebcf9f-shaped
record: its emit-only receipt names the predecessor, the recorded sizing and `stop_after=plan`, keeps the relay
provenance and the ledger rows, and mints nothing. An unbindable predecessor is a typed refusal decided before
any gate mints."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID, SIZING_REL, _repo
from coordinator_core.hooks.tests.test_submit_engine_ask_revise_stop_after_named_refire import (
    NEW, RELAYED_ASK, UNKNOWN_ID, ledger_rows, record_dirs, refire_args, revised_resumed_run,
)
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RELAYED_ASK_FILE, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import host_native_call
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
MINTED_ID = "ask-20261129T043057-888e1b"
NATIVE_PREFIX = "coordinator-invoke engine_ask.submit "


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch):
    """An owner session through the op's real gates; a minting emit, a resume emit and the fire call are recorded."""
    fired: list = []
    minted: list = []
    resumed: list = []

    def emit(params, root):
        if params.get("sizing_path") == SIZING_REL:
            resumed.append(params)
            script = Path(root) / "emitted.js"
            script.write_text("// resume\n", encoding="utf-8")
            return {"path": str(script), "run_id": HALTED_ID, "fire_args": {}}
        minted.append(params)
        (Path(root) / RECORD_DIR_ROOT / MINTED_ID).mkdir(parents=True, exist_ok=True)
        return {"path": str(Path(root) / "emitted.js"), "run_id": MINTED_ID, "fire_args": {}}

    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(hook, "_default_emit", emit)
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    monkeypatch.setattr(
        fire_op, "_workflow_fire", lambda params, cwd: fired.append(params) or {"fire_id": "f1", "run_id": params.get("run_id")}
    )
    return fired, minted, resumed


def _native_params(reply: dict, root: Path) -> dict:
    """The params of the revise reply's own next.call as a Codex host runs it, plus the submit's session and cwd."""
    native = host_native_call(reply["next"]["call"], "codex")
    assert native.startswith(NATIVE_PREFIX) and native.endswith("'"), native
    params = json.loads(native[len(NATIVE_PREFIX) + 1:-1])
    assert params["resume_run_id"] == HALTED_ID and params["stop_after"] == "plan" and params["resume_in_place"] is True
    return {**params, "session_id": SESSION, "cwd": str(root), "fire": False}


def _submit(params: dict, root: Path) -> dict:
    return op._engine_ask_submit(params, root)


def test_the_revises_own_codex_refire_binds_the_named_run_and_emits_without_minting(tmp_path: Path, stubs) -> None:
    fired, minted, resumed = stubs
    root = _repo(tmp_path)
    reply = revised_resumed_run(root)
    params = _native_params(reply, root)
    rd = record_dir(root, HALTED_ID)
    before_dirs, before_rows = record_dirs(root), ledger_rows(root)
    relay_before = (rd / RELAYED_ASK_FILE).read_bytes()
    out = _submit(params, root)
    assert "refused" not in out and "minted_run_id" not in out, out
    assert out["resumed_from"] == HALTED_ID and out["run_id"] == HALTED_ID
    assert out["stop_after"] == "plan"
    assert out["sizing_rel"] == SIZING_REL
    assert fired == [] and minted == []
    assert [p["sizing_path"] for p in resumed] == [SIZING_REL]
    assert record_dirs(root) == before_dirs
    assert ledger_rows(root) == before_rows and b"also cover Windows" in before_rows
    assert (rd / RELAYED_ASK_FILE).read_bytes() == relay_before and RELAYED_ASK.encode() in relay_before
    assert halted_run.revised_halt(rd)


@pytest.mark.parametrize(
    "case, needle",
    [
        ("unknown-id", UNKNOWN_ID),
        ("unreadable-marker", HALTED_ID),
        ("live-resumer", HALTED_ID),
        ("no-sizing", HALTED_ID),
        ("engine-differs-without-in-place", "resume_in_place"),
    ],
)
def test_an_unbindable_predecessor_is_refused_typed_before_any_mint_and_writes_nothing(
    tmp_path: Path, stubs, monkeypatch: pytest.MonkeyPatch, case: str, needle: str
) -> None:
    fired, minted, resumed = stubs
    root = _repo(tmp_path)
    reply = revised_resumed_run(root)
    params = _native_params(reply, root)
    rd = record_dir(root, HALTED_ID)
    marker = rd / halted_run.HALTED_FILE
    if case == "unknown-id":
        params["resume_run_id"] = UNKNOWN_ID
    elif case == "unreadable-marker":
        marker.write_text("{not json", encoding="utf-8")
    elif case == "live-resumer":
        monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    elif case == "no-sizing":
        record = json.loads(marker.read_text(encoding="utf-8"))
        record.pop("sizing_rel", None)
        marker.write_text(json.dumps(record), encoding="utf-8")
        for name in halted_run.SIZING_REPAIR_SOURCES:
            (rd / name).unlink(missing_ok=True)
    else:
        del params["resume_in_place"]
    before_dirs = record_dirs(root)
    before_files = {p.name: p.read_bytes() for p in rd.iterdir() if p.is_file()}
    out = _submit(params, root)
    assert out.get("refused") == "gate-refused", out
    assert needle in out["reason"] and (UNKNOWN_ID if case == "unknown-id" else HALTED_ID) in out["reason"]
    assert "minted_run_id" not in out
    assert fired == [] and minted == [] and resumed == []
    assert record_dirs(root) == before_dirs
    assert {p.name: p.read_bytes() for p in rd.iterdir() if p.is_file()} == before_files
