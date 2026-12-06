"""The deferred launcher resumes a halted run through dispatch.resume_paused, never through dispatch.minted_run."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_mint_or_refuse import RUN_ID, _mint
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

repo = real.repo
SCRIPT = "/abs/state/warp/run/resume-script.workflow.mjs"
FIRE = {"repoRoot": "/abs"}


def _halt(root: Path, **marker) -> None:
    rdir = root / RECORD_DIR_ROOT / RUN_ID
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": "halted", **marker}), encoding="utf-8")


def _resume_reply(**extra) -> dict:
    return {"exit_code": 0, "run_id": RUN_ID, "script_path": SCRIPT, "fire_args": FIRE, **extra}


def _never_started(monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("a halted run must not be started through dispatch.minted_run")

    monkeypatch.setattr(minted_run, "start_args", boom)


def test_an_unrevised_halted_run_resumes_with_the_resume_script_and_fire_args(repo, monkeypatch):
    _mint(repo, script=True)
    _halt(repo)
    _never_started(monkeypatch)
    seen = []
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda params, root: seen.append(params) or _resume_reply())
    env = mod._direct_start(repo, RUN_ID, time.monotonic() + 5)
    assert seen == [{"run_id": RUN_ID}]
    hso = env["hookSpecificOutput"]
    assert hso["updatedInput"] == {"scriptPath": SCRIPT, "args": FIRE}
    assert "resumed" in hso["permissionDecisionReason"] and "overrun" not in hso["permissionDecisionReason"]


def test_a_refused_resume_falls_back(repo, monkeypatch):
    _mint(repo, script=True)
    _halt(repo)
    _never_started(monkeypatch)
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda params, root: {"exit_code": 1, "error": "no"})
    assert mod._direct_start(repo, RUN_ID, time.monotonic() + 5) is None


def test_a_revised_halted_run_resumes_only_when_the_script_carries_the_revision(repo, monkeypatch):
    _mint(repo, script=True)
    _halt(repo, revised_at="2026-12-05T01:00:00Z")
    _never_started(monkeypatch)
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda params, root: _resume_reply(revision_applied=False))
    assert mod._direct_start(repo, RUN_ID, time.monotonic() + 5) is None
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda params, root: _resume_reply())
    assert mod._direct_start(repo, RUN_ID, time.monotonic() + 5) is None
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda params, root: _resume_reply(revision_applied=True))
    env = mod._direct_start(repo, RUN_ID, time.monotonic() + 5)
    assert env["hookSpecificOutput"]["updatedInput"]["scriptPath"] == SCRIPT


def test_a_minted_only_run_still_starts_through_minted_run(repo, monkeypatch):
    _mint(repo, script=True)
    monkeypatch.setattr(halt_pauses, "resume_paused", lambda *a, **k: pytest.fail("not halted"))
    env = mod._direct_start(repo, RUN_ID, time.monotonic() + 5)
    assert env is not None and "overrun" in env["hookSpecificOutput"]["permissionDecisionReason"]
