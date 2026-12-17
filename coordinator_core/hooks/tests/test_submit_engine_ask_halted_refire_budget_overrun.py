"""A sizing refire of a halted run that overruns the hook budget leaves one live run: the spooled ask names the
halted run, so its drain resumes it and never mints a second vehicle for the sizing."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import (
    HALTED_ID,
    RECORD_DIR_ROOT,
    SIZING_REL,
    _hso,
    _payload,
    _repo,
    seams,  # noqa: F401  (fixture)
)
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.halted_run import STATUS_HALTED, _read

pytestmark = pytest.mark.complete


@pytest.fixture
def overrunning(monkeypatch: pytest.MonkeyPatch):
    """The hook budget forced to overrun before the halted run is resolved: `_resume_route` blocks past the answer deadline."""
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "0.4")
    release = threading.Event()
    real_route = mod._resume_route
    monkeypatch.setattr(mod, "_resume_route", lambda *a, **k: release.wait(30.0) and (None, None))
    yield real_route
    release.set()


def _spooled_payload(root: Path) -> dict:
    (spool_id,) = record.list_pending(str(root))
    return json.loads(record.read_entry(record.entry_path(str(root), spool_id))[1])


def _run_dirs(root: Path) -> list:
    return sorted(p.name for p in (root / RECORD_DIR_ROOT).iterdir() if p.is_dir())


def test_an_overrun_before_the_halted_lookup_spools_the_ask_pinned_to_the_halted_run(tmp_path, seams, overrunning):  # noqa: F811
    _, emitted, emit = seams
    root = _repo(tmp_path)
    env = mod.evaluate(_payload(root), emit=emit)
    assert _hso(env)["permissionDecision"] == "allow" and "SPOOLED as" in json.dumps(env), env
    assert _spooled_payload(root)["tool_input"]["args"]["resume_run_id"] == HALTED_ID
    assert emitted == [] and _run_dirs(root) == [HALTED_ID]
    assert (_read(root / RECORD_DIR_ROOT / HALTED_ID) or {}).get("status") == STATUS_HALTED


def test_the_pinned_spool_entry_drains_into_the_halted_run_not_a_second_one(tmp_path, seams, overrunning, monkeypatch):  # noqa: F811
    _, emitted, emit = seams
    root = _repo(tmp_path)
    mod.evaluate(_payload(root), emit=emit)
    stored = _spooled_payload(root)
    monkeypatch.setattr(mod, "_resume_route", overrunning)  # the drain's evaluate runs the real route
    env = mod.evaluate(stored, emit=emit)
    assert _hso(env)["permissionDecision"] == "allow", env
    assert Path(_hso(env)["updatedInput"]["scriptPath"]).name == f"{HALTED_ID}.workflow.mjs"
    assert emitted == [] and _run_dirs(root) == [HALTED_ID]


def test_a_sizing_with_no_halted_run_spools_unpinned(tmp_path, seams, overrunning):  # noqa: F811
    _, _, emit = seams
    root = _repo(tmp_path)
    (root / RECORD_DIR_ROOT / HALTED_ID / "halted.json").unlink()
    env = mod.evaluate(_payload(root), emit=emit)
    assert "SPOOLED as" in json.dumps(env), env
    assert "resume_run_id" not in _spooled_payload(root)["tool_input"]["args"]


def test_a_fresh_refire_is_never_pinned_to_the_halted_run(tmp_path, seams, overrunning):  # noqa: F811
    _, _, emit = seams
    root = _repo(tmp_path)
    payload = _payload(root)
    payload["tool_input"]["args"]["fresh"] = True
    mod.evaluate(payload, emit=emit)
    assert "resume_run_id" not in _spooled_payload(root)["tool_input"]["args"]


def test_a_stalled_halted_listing_is_handed_to_the_spool_never_to_a_fresh_mint(tmp_path, seams, monkeypatch):  # noqa: F811
    _ = seams
    root = _repo(tmp_path, record=False)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_run.halted_run_to_resume", lambda *a, **k: None)
    real = mod._bounded_call
    monkeypatch.setattr(
        mod, "_bounded_call", lambda key, fn, deadline_ms=None: hrr.STALLED if key[0] == "halted-listing" else real(key, fn, deadline_ms)
    )
    sentinel = {"hookSpecificOutput": {"permissionDecision": "allow", "additionalContext": "SPOOLED"}}
    monkeypatch.setattr(mod, "_refire_fallback_spool", lambda *a, **k: sentinel)
    env, result = mod._resume_route(root, SIZING_REL, _payload(root), {}, "s1", None, reserved_run_id="ask-20261029T000000-aaaaaa")
    assert env is sentinel and result is None
