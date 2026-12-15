"""A refire of a review-only sizing keeps review-only scope, a refused queued refire is never left reading as
queued, and a retry whose critique was already delivered is not spooled."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import notice
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import halt_split_tree, pending_oracle, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-11/thing.md"
REMIND = unlanded_ask.REMIND_EVERY_S


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sizing(root: Path, extra: str = "") -> None:
    (root / SIZING).write_text(f"status: routed\nplan: \"{PLAN}\"\n{extra}", encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / SIZING).parent.mkdir(parents=True)
    _sizing(root)
    (root / PLAN).parent.mkdir(parents=True)
    (root / PLAN).write_text("# Plan\n", encoding="utf-8")
    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (False, "host-gone"))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid == "sess-1")
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda root, sizing: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: True)
    unlanded_ask.reset()
    return root


def _halted_run(root: Path, now: float, marker_extra: dict | None = None) -> str:
    run = "ask-" + datetime.fromtimestamp(now - 7200, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-aaaaaa"
    rd = root / "state" / "warp" / run
    rd.mkdir(parents=True)
    stage = {"stage": "halted", "last_activity_at": _iso(now - 7200), "started_at": _iso(now - 7260),
             "session_id": "sess-1", "submitter_session_id": "sess-1"}
    (rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    marker = {"status": "halted", "halted": "x", "sizing_rel": SIZING, **(marker_extra or {})}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    return run


def _entries(root: Path) -> list:
    out = []
    for sid in spool.list_pending(str(root)):
        header, payload = spool.read_entry(spool.entry_path(str(root), sid))
        out.append((header, json.loads(payload)))
    return out


def _state(root: Path) -> dict:
    return json.loads((root / ".coordinator-local" / "unlanded-ask" / "state.json").read_text())


def test_a_review_only_sizing_refire_carries_review_only_scope(repo) -> None:
    _sizing(repo, "review_only: true\n")
    now = time.time()
    run = _halted_run(repo, now)

    unlanded_ask.tick(repo, now)

    ((header, body),) = _entries(repo)
    args = body["tool_input"]["args"]
    assert args["resume_run_id"] == run and args["review_only"] is True
    assert header["scope"] == pending_oracle.REVIEW_ONLY_SCOPE


def test_the_spooled_review_only_args_pass_the_submit_hook_key_gate(repo) -> None:
    from coordinator_core.hooks import submit_engine_ask
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import unknown_keys_refusal

    _sizing(repo, "review_only: true\n")
    now = time.time()
    _halted_run(repo, now)
    unlanded_ask.tick(repo, now)

    ((_, body),) = _entries(repo)
    args = body["tool_input"]["args"]
    assert unknown_keys_refusal("args", args, submit_engine_ask._ARGS_KEYS) is None
    assert unknown_keys_refusal("args", {**args, "bogus_key": 1}, submit_engine_ask._ARGS_KEYS) is not None


def test_a_scope_review_only_sizing_is_review_only(repo) -> None:
    _sizing(repo, "scope: review-only\n")
    assert pending_oracle.sizing_scope(repo, SIZING) == pending_oracle.REVIEW_ONLY_SCOPE


def test_a_build_sizing_refire_carries_no_review_only_scope(repo) -> None:
    now = time.time()
    _halted_run(repo, now)

    unlanded_ask.tick(repo, now)

    ((header, body),) = _entries(repo)
    assert "review_only" not in body["tool_input"]["args"] and "scope" not in header
    assert pending_oracle.sizing_scope(repo, SIZING) is None


def test_a_refused_queued_refire_is_recorded_not_left_as_queued(repo) -> None:
    now = time.time()
    run = _halted_run(repo, now)
    unlanded_ask.tick(repo, now)
    (line,) = [n["reason"] for n in notice.consume_notices(str(repo), "sess-1")]
    assert "the engine re-runs it" in line
    (sid,) = spool.list_pending(str(repo))
    spool.claim(str(repo), sid)
    spool.withdraw(str(repo), sid, "unfireable: SizingFireRefused: sizing-object not found on disk", by="drain")

    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    refused = _state(repo)["sizings"]["2026-11-30-thing-aaaaaa"]["refire_refused"]
    assert refused["run_id"] == run and "SizingFireRefused" in refused["reason"]
    assert [k for k, v in _state(repo)["notified"].items() if v.get("cause") == "refired"] == []
    assert [n["reason"] for n in notice.consume_notices(str(repo), "sess-1")] == []


def test_a_later_outstanding_entry_clears_the_refusal_record(repo) -> None:
    now = time.time()
    _halted_run(repo, now)
    unlanded_ask.tick(repo, now)
    (sid,) = spool.list_pending(str(repo))
    spool.claim(str(repo), sid)
    spool.withdraw(str(repo), sid, "unfireable: SizingFireRefused: x", by="drain")
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)
    assert "refire_refused" in _state(repo)["sizings"]["2026-11-30-thing-aaaaaa"]

    payload = {"tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask",
                                                          "args": {"sizing": SIZING, "repo": str(repo)}},
               "session_id": "peer", "tool_use_id": "tu-1"}
    spool.spool_ask(str(repo), json.dumps(payload).encode("utf-8"), session_id="peer", tool_use_id="tu-1",
                    reason="peer ask")
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 2000)

    assert len(_entries(repo)) == 1
    assert "refire_refused" not in _state(repo)["sizings"]["2026-11-30-thing-aaaaaa"]


@pytest.mark.parametrize("how", ["file", "marker"])
def test_a_retry_whose_critique_was_already_delivered_is_not_spooled(repo, how) -> None:
    now = time.time()
    if how == "marker":
        run = _halted_run(repo, now, {"critique_delivered": True})
    else:
        run = _halted_run(repo, now)
        (repo / "state" / "warp" / run / pending_oracle.CRITIQUE_DELIVERED_FILE).write_text("{}", encoding="utf-8")

    acts = unlanded_ask.tick(repo, now)

    assert [a for a in acts if a["action"] == "refire"] == []
    assert _entries(repo) == []
    assert pending_oracle.critique_delivered(repo, run) is True


def test_a_run_with_no_delivered_critique_is_still_refired(repo) -> None:
    now = time.time()
    run = _halted_run(repo, now)

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert pending_oracle.critique_delivered(repo, run) is False
    assert os.path.isdir(spool.spool_dir(str(repo)))
