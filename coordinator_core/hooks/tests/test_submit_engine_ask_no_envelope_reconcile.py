"""`hooks.submit_engine_ask_reconcile` names the runs a submission minted, or none, for a caller whose engine leg gave no envelope."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE

pytestmark = pytest.mark.complete

repo = real.repo
SIZING = "state/sizings/2026-12-01-reconcile.yaml"
OTHER_SIZING = "state/sizings/2026-12-01-other.yaml"
SESSION = "sess-real-emit"
RUN_ID = "ask-20261201T210000-aaaaaa"
PEER_ID = "ask-20261201T210001-bbbbbb"


def _mint(root: Path, run_id: str, *, sizing: str | None = None, session: str = SESSION, ask_sha: str | None = None, stage: bool = True) -> None:
    run_token.mint(root, run_id, f"{RECORD_DIR_ROOT}/{run_id}.workflow.mjs", session_id=session, sizing_rel=sizing, ask_sha256=ask_sha)
    if stage:
        d = root / RECORD_DIR_ROOT / run_id
        d.mkdir(parents=True)
        (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")


def _ask(root: Path, args, started_at: float) -> dict:
    return mod._reconcile_handler({"payload": real._payload(root, args), "started_at": started_at})


def test_a_sizing_submission_that_minted_a_run_names_it(repo):
    started = time.time() - 5
    _mint(repo, RUN_ID, sizing=SIZING)
    answer = _ask(repo, {"sizing": SIZING}, started)
    assert answer["status"] == "minted" and answer["run_ids"] == [RUN_ID] and answer["staged"] == [RUN_ID]
    assert RUN_ID in answer["text"] and "Do not re-submit" in answer["text"] and "may have been emitted" not in answer["text"]


def test_a_sizing_submission_that_minted_nothing_says_none(repo):
    answer = _ask(repo, {"sizing": SIZING}, time.time() - 5)
    assert answer["status"] == "none" and answer["run_ids"] == []
    assert "safe" in answer["text"]


def test_a_run_minted_before_the_start_or_for_another_sizing_is_not_this_submissions(repo):
    _mint(repo, RUN_ID, sizing=SIZING)
    _mint(repo, PEER_ID, sizing=OTHER_SIZING)
    late = _ask(repo, {"sizing": SIZING}, time.time() + 60)
    assert late["status"] == "none"
    other = _ask(repo, {"sizing": SIZING}, time.time() - 5)
    assert other["run_ids"] == [RUN_ID]


def test_a_minted_token_without_a_staged_run_dir_is_still_a_minted_run(repo):
    _mint(repo, RUN_ID, sizing=SIZING, stage=False)
    answer = _ask(repo, {"sizing": SIZING}, time.time() - 5)
    assert answer["status"] == "minted" and answer["run_ids"] == [RUN_ID] and answer["staged"] == []


def test_a_raw_ask_matches_by_its_own_hash_before_the_session_window(repo):
    text = "build the reconcile op"
    _mint(repo, RUN_ID, ask_sha=mod.normalized_ask_hash(text), session="sess-other")
    _mint(repo, PEER_ID)
    answer = _ask(repo, {"ask": text, "source": "relayed"}, time.time() - 5)
    assert answer["status"] == "minted" and answer["run_ids"] == [RUN_ID] and answer["basis"] == "ask"


def test_a_raw_ask_without_a_hash_match_names_the_session_window_and_says_so(repo):
    _mint(repo, PEER_ID)
    answer = _ask(repo, {"ask": "an ask no token hashes", "source": "relayed"}, time.time() - 5)
    assert answer["run_ids"] == [PEER_ID] and answer["basis"] == "session_window" and "sibling" in answer["text"]


def test_no_start_time_is_unknown_not_none(repo):
    answer = mod._reconcile_handler({"payload": real._payload(repo, {"sizing": SIZING})})
    assert answer["status"] == "unknown"


def test_a_stalled_record_read_is_unknown_within_the_scan_grace(repo, monkeypatch):
    def stalled(root):
        time.sleep(5)
        return []

    monkeypatch.setattr(run_token, "live_records", stalled)
    monkeypatch.setattr(mod, "_SCAN_GRACE_S", 0.1)
    started = time.monotonic()
    answer = _ask(repo, {"sizing": SIZING}, time.time() - 5)
    assert answer["status"] == "unknown" and time.monotonic() - started < 2


def test_the_op_lists_no_warp_dir_and_spawns_nothing(repo, monkeypatch):
    _mint(repo, RUN_ID, sizing=SIZING)
    warp = repo / RECORD_DIR_ROOT
    real_iterdir = Path.iterdir

    def guarded(self):
        assert self != warp, "the reconcile listed the warp dir"
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("the reconcile spawned a process"))
    assert _ask(repo, {"sizing": SIZING}, time.time() - 5)["run_ids"] == [RUN_ID]
