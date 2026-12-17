"""A released held ask mints only the payload's run (its resume_run_id, else its sizing), never the typed blocker's run."""

from __future__ import annotations

import time

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.ops.dispatch_emit import blocker_check, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

SIZING = "state/sizings/2026-12/2026-12-11-fusion-89aa0f.yaml"
OTHER_SIZING = "state/sizings/2026-12/2026-12-11-photo-prep-84ef07.yaml"
RESUME = "warp-2026-12-11-fusion-89aa0f-20261211T150925-e9f9d0"
BLOCKER_RUN = "warp-2026-12-11-photo-prep-84ef07-20261212T133805-b3c9f8"
AFTER = "warp-2026-12-11-photo-prep-84ef07-20261211T165908-a84eb9"
SESSION = "sess1"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(drain, "_default_fire", lambda root, run_id: {"fire_id": "default-" + run_id, "state": "running"})
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict(blocker_check.CLEARED, {}))


@pytest.fixture
def tokens(monkeypatch):
    """The live run tokens the drain sees; a test appends records."""
    live: list = []
    monkeypatch.setattr(run_token, "live_records", lambda root: iter(list(live)))
    monkeypatch.setattr(run_token, "_read_rec", lambda root, run_id, **kw: next((r for r in live if r["run_id"] == run_id), None))
    return live


def _token(run_id, sizing, session=SESSION):
    return {"run_id": run_id, "session_id": session, "kind": "ask", "minted_at": time.time(), "sizing_rel": sizing}


def _hold(root, args):
    sizing_file = root / SIZING
    sizing_file.parent.mkdir(parents=True, exist_ok=True)
    sizing_file.write_text("status: open\n", encoding="utf-8")
    payload = {"tool_name": "Workflow", "session_id": SESSION, "tool_use_id": "tu1", "tool_input": {"name": "ask", "args": args}}
    return held.hold(root, payload, [{"kind": "run_end", "ref": AFTER}], session_id=SESSION, tool_use_id="tu1")


class Engine:
    """Allows with a reason naming no ask-* id; `mint_token` adds the live token a real resume re-stamps."""

    def __init__(self, root, mint_token=None):
        self.root, self.mint_token, self.calls = root, mint_token, 0

    def __call__(self, payload):
        self.calls += 1
        if self.mint_token:
            self.mint_token()
        script = self.root / RUN_DIR_ROOT / "script.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("// script", encoding="utf-8")
        return {"hookSpecificOutput": {
            "permissionDecision": "allow",
            "updatedInput": {"scriptPath": str(script), "args": {"runToken": "t"}},
            "permissionDecisionReason": "Submitted to the engine.",
        }}


def _run_dir(root, run_id):
    (root / RUN_DIR_ROOT / run_id).mkdir(parents=True, exist_ok=True)


def _header(root, sid, suffix):
    return record.read_entry(record.entry_path(str(root), sid, suffix))[0]


def test_a_release_with_a_resume_run_id_mints_that_run_not_the_blockers_lone_token(tmp_path, tokens):
    _run_dir(tmp_path, RESUME)
    _run_dir(tmp_path, BLOCKER_RUN)
    tokens.append(_token(BLOCKER_RUN, OTHER_SIZING))
    sid = _hold(tmp_path, {"sizing": SIZING, "resume_run_id": RESUME, "after_run": {"kind": "run_end", "run_id": AFTER}})
    engine = Engine(tmp_path, mint_token=lambda: tokens.append(_token(RESUME, SIZING, session="owner")))

    counts = drain.run(str(tmp_path), evaluate=engine)

    assert counts["failed"] == 0 and counts["minted"] == 1
    assert _header(tmp_path, sid, record.MINTED_SUFFIX)["run_id"] == RESUME


def test_a_release_whose_only_candidate_is_another_sizings_token_fails_and_stays_pending(tmp_path, tokens):
    _run_dir(tmp_path, BLOCKER_RUN)
    tokens.append(_token(BLOCKER_RUN, OTHER_SIZING))
    sid = _hold(tmp_path, {"sizing": SIZING})

    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))

    assert counts["failed"] == 1 and counts["minted"] == 0
    assert record.list_pending(str(tmp_path)) == [sid]


def test_a_release_still_recognises_a_live_run_of_the_payloads_own_sizing(tmp_path, tokens):
    _run_dir(tmp_path, BLOCKER_RUN)
    tokens.append(_token(BLOCKER_RUN, SIZING))
    sid = _hold(tmp_path, {"sizing": SIZING})

    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))

    assert counts["failed"] == 0 and counts["withdrawn"] == 1
    assert record.list_pending(str(tmp_path)) == [] and sid not in record.list_pending(str(tmp_path))


def test_a_run_named_by_the_hook_that_is_not_the_payloads_is_refused(tmp_path, tokens):
    _run_dir(tmp_path, "ask-20261212T133805-b3c9f8")
    tokens.append(_token("ask-20261212T133805-b3c9f8", OTHER_SIZING))
    sid = _hold(tmp_path, {"sizing": SIZING})

    def names_blocker_run(payload):
        env = Engine(tmp_path)(payload)
        env["hookSpecificOutput"]["permissionDecisionReason"] = "Submitted to the engine as run ask-20261212T133805-b3c9f8."
        return env

    counts = drain.run(str(tmp_path), evaluate=names_blocker_run)

    assert counts["failed"] == 1 and record.list_pending(str(tmp_path)) == [sid]


def test_a_resumed_asks_successor_run_of_the_payloads_sizing_is_accepted_and_another_sizings_refused(tmp_path, tokens):
    tokens.append(_token(BLOCKER_RUN, SIZING))
    tokens.append(_token(AFTER, OTHER_SIZING))
    resumed = {"tool_input": {"args": {"sizing": SIZING, "resume_run_id": RESUME}}}

    assert drain._payload_run_matches(tmp_path, resumed, BLOCKER_RUN) is True
    assert drain._payload_run_matches(tmp_path, resumed, AFTER) is False


def test_payload_run_matches_both_sides(tmp_path, tokens):
    tokens.append(_token(BLOCKER_RUN, OTHER_SIZING))
    sized = {"tool_input": {"args": {"sizing": SIZING}}}
    resumed = {"tool_input": {"args": {"sizing": SIZING, "resume_run_id": RESUME}}}
    bare = {"tool_input": {"args": {"ask": "do the thing"}}}
    assert drain._payload_run_matches(tmp_path, sized, BLOCKER_RUN) is False
    assert drain._payload_run_matches(tmp_path, resumed, RESUME) is True
    assert drain._payload_run_matches(tmp_path, bare, BLOCKER_RUN) is True
