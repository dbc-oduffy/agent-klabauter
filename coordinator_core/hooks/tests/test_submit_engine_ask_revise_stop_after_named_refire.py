"""The refire `workflow.revise stop_after=plan` returns on a halted run, fired verbatim through the Workflow hook
against an ebcf9f-shaped record (status resumed after the revise, a dead resumer, another engine's stamp), binds
the named run, parks at plan and reads its sizing from the marker; an unbindable predecessor is a typed refusal
that mints nothing."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (
    HALTED_ID, SIZING_REL, _hso, _repo, seams,  # noqa: F401 (seams is a fixture)
)
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import halted_run, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RELAYED_ASK_FILE, record_dir

pytestmark = pytest.mark.complete

RELAYED_ASK = "build the op, relayed by an EM"
OLD, NEW = "a" * 40, "b" * 40
UNKNOWN_ID = "warp-2026-10-29-resume-fixture-20261029T020202-def456"
SIZING_DOC = {
    "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
    "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
    "premise": {"provenance": "not-applicable", "evidence": "fixture"},
    "pm_verbatims": [{"turn": 1, "text": "build the op"}],
}


def revised_resumed_run(root: Path, *, engine: str = OLD) -> dict:
    """Revise the halted run `_repo` built with stop_after=plan, then flip its marker to `resumed` under another
    engine's stamp, as a resume fire after the revise leaves it. Returns the revise reply."""
    (root / SIZING_REL).write_text(yaml.safe_dump(SIZING_DOC, sort_keys=False), encoding="utf-8")
    rd = record_dir(root, HALTED_ID)
    rl.start(root, HALTED_ID)
    rl.bind(root, HALTED_ID, SIZING_REL, ask_text="a raw ask")
    (rd / RELAYED_ASK_FILE).write_text(RELAYED_ASK + "\n", encoding="utf-8")
    reply = rl._handler(
        {"run_id": HALTED_ID, "verbatim": "also cover Windows", "stop_after": "plan"}, repo_root=root
    )
    assert halted_run.mark_resumed(rd)
    marker = rd / halted_run.HALTED_FILE
    marker.write_text(json.dumps({**json.loads(marker.read_text(encoding="utf-8")), "engine_sha": engine}), encoding="utf-8")
    return reply


def refire_args(reply: dict) -> dict:
    """The args of the revise reply's own next.call, parsed, never hand-built."""
    assert reply["next"]["kind"] == "refire", reply
    match = re.fullmatch(r'Workflow\(\{name: "coordinator:engine-ask", args: (\{.*\})\}\)', reply["next"]["call"], re.S)
    assert match, reply["next"]["call"]
    return json.loads(match.group(1))


def _fire(root: Path, args: dict) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1", "tool_use_id": "toolu_x",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args},
    }


def record_dirs(root: Path) -> set[str]:
    base = root / RECORD_DIR_ROOT
    return {p.name for p in base.iterdir()} if base.is_dir() else set()


def ledger_rows(root: Path) -> bytes:
    return (record_dir(root, HALTED_ID) / "requirements.md").read_bytes()


@pytest.fixture
def minting(seams, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """An emit that would mint a fresh `ask-` run dir if the submit reached it."""
    _, emitted, _ = seams

    def emit(params, root):
        emitted.append(params)
        (root / RECORD_DIR_ROOT / "ask-20261129T043057-888e1b").mkdir(parents=True, exist_ok=True)
        return {"path": str(root / "emitted.js"), "run_id": "ask-20261129T043057-888e1b", "fire_args": {}}

    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: False)
    return emitted, emit


def test_the_revise_reply_names_the_halted_run_in_a_sizing_free_call(tmp_path: Path, minting) -> None:
    root = _repo(tmp_path)
    args = refire_args(revised_resumed_run(root))
    assert args == {
        "ask": RELAYED_ASK, "source": "relayed", "resume_run_id": HALTED_ID, "resume_in_place": True, "stop_after": "plan",
    }
    assert "sizing" not in args and "fresh" not in args


def test_the_revises_own_refire_binds_the_named_run_and_parks_at_plan(tmp_path: Path, minting) -> None:
    emitted, emit = minting
    root = _repo(tmp_path)
    args = refire_args(revised_resumed_run(root))
    before_dirs, before_rows = record_dirs(root), ledger_rows(root)
    env = mod.evaluate(_fire(root, args), emit=emit)
    out = _hso(env)
    assert out["permissionDecision"] == "allow", out
    assert out["resumed_from"] == HALTED_ID and out["run_id"] == HALTED_ID
    assert out["stop_after"] == "plan"
    assert out["sizing_rel"] == SIZING_REL
    assert f"resumed_from={HALTED_ID}" in out["additionalContext"] and "stop_after=plan" in out["additionalContext"]
    assert "minted_run_id" not in json.dumps(env)
    assert emitted == []
    assert record_dirs(root) == before_dirs
    assert ledger_rows(root) == before_rows
    assert "also cover Windows" in before_rows.decode("utf-8")
    assert halted_run.revised_halt(record_dir(root, HALTED_ID))


def test_the_named_lookup_is_one_cold_bounded_read_within_the_hook_deadline(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted, emit = minting
    root = _repo(tmp_path)
    args = refire_args(revised_resumed_run(root))
    mod._INFLIGHT.clear()
    calls: list = []
    real = mod._bounded_call

    def spy(key, fn, deadline_ms=None):
        value = real(key, fn, deadline_ms)
        calls.append((key[0] if isinstance(key, tuple) else key, value is hrr.STALLED))
        return value

    monkeypatch.setattr(mod, "_bounded_call", spy)
    started = time.process_time()
    out = _hso(mod.evaluate(_fire(root, args), emit=emit))
    spent = time.process_time() - started
    assert out["permissionDecision"] == "allow" and out["resumed_from"] == HALTED_ID, out
    assert [stalled for name, stalled in calls if name == "named-halt"] == [False]
    assert spent < mod._READ_DEADLINE_MS / 1000.0, spent
    assert emitted == []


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
def test_an_unbindable_predecessor_is_a_typed_refusal_that_mints_nothing(
    tmp_path: Path, minting, monkeypatch: pytest.MonkeyPatch, case: str, needle: str
) -> None:
    emitted, emit = minting
    root = _repo(tmp_path)
    args = refire_args(revised_resumed_run(root))
    marker = record_dir(root, HALTED_ID) / halted_run.HALTED_FILE
    if case == "unknown-id":
        args["resume_run_id"] = UNKNOWN_ID
    elif case == "unreadable-marker":
        marker.write_text("{not json", encoding="utf-8")
    elif case == "live-resumer":
        monkeypatch.setattr(halted_run, "fire_live", lambda *a, **k: True)
    elif case == "no-sizing":
        record = json.loads(marker.read_text(encoding="utf-8"))
        record.pop("sizing_rel", None)
        marker.write_text(json.dumps(record), encoding="utf-8")
        for name in halted_run.SIZING_REPAIR_SOURCES:
            (marker.parent / name).unlink(missing_ok=True)
    else:
        del args["resume_in_place"]
    before_dirs = record_dirs(root)
    env = mod.evaluate(_fire(root, args), emit=emit)
    out = _hso(env)
    assert out["permissionDecision"] == "deny", out
    reason = out["permissionDecisionReason"]
    assert needle in reason and (UNKNOWN_ID if case == "unknown-id" else HALTED_ID) in reason
    assert emitted == []
    assert "minted_run_id" not in json.dumps(env)
    assert record_dirs(root) == before_dirs
