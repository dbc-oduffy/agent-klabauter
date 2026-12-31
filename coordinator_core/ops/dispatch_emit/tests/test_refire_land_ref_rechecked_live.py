"""A land-ref refusal recorded at a halt is never a gate input: the refire path re-reads the live land ref every fire."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import unlanded_ask, upstream_behind
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
PLAN = "docs/plans/2026-11/thing.md"
STALE = "land ref main is 2 ahead of and 3 behind origin/main and has unique local commits"


def git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def commit(root: Path, name: str, body: str | None = None) -> None:
    (root / name).write_text((body or name) + "\n", encoding="utf-8", newline="\n")
    git(root, "add", name)
    git(root, "commit", "-q", "-m", name)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repo 2 ahead of and 3 behind its origin, with a run halted on that land-ref text."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(root, "remote", "add", "origin", str(origin))
    git(root, "push", "-q", "-u", "origin", "HEAD")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    for name in ("o1", "o2", "o3"):
        commit(other, name)
    git(other, "push", "-q", "origin", "HEAD")
    git(root, "fetch", "-q", "origin")
    commit(root, "o1", "conflicting local edit")  # a conflict, so the engine's own clean merge never applies
    commit(root, "l2")
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text(f"status: routed\nplan: \"{PLAN}\"\n", encoding="utf-8")
    (root / PLAN).parent.mkdir(parents=True)
    (root / PLAN).write_text("# Plan\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "state")
    commit(root, "l3")  # keep 3 ahead; the recorded text below is the stale one

    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (False, "host-gone"))
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda r, s: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda r: [])
    unlanded_ask.reset()

    now = time.time()
    run = "ask-" + datetime.fromtimestamp(now - 7200, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-aaaaaa"
    rd = root / "state" / "warp" / run
    rd.mkdir(parents=True)
    (rd / "run-stage.json").write_text(json.dumps({
        "stage": "halted", "last_activity_at": _iso(now - 7200), "started_at": _iso(now - 7260),
        "session_id": "sess-1", "submitter_session_id": "sess-1",
    }), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (rd / "halted.json").write_text(json.dumps({
        "status": "halted", "halted": "land-ref-behind-upstream", "reason": STALE, "sizing_rel": SIZING,
    }), encoding="utf-8")
    return root, run, now


def _refires(root: Path) -> list:
    out = []
    for sid in spool.list_pending(str(root)):
        _, payload = spool.read_entry(spool.entry_path(str(root), sid))
        out.append(json.loads(payload)["tool_input"]["args"]["resume_run_id"])
    return out


def test_a_refire_after_the_land_ref_caught_up_proceeds_and_carries_no_recorded_text(world) -> None:
    root, run, now = world
    assert upstream_behind.check(root, run, mutate=False).state == upstream_behind.DIVERGED

    held = unlanded_ask.tick(root, now)
    assert [(a["action"], a["run_id"]) for a in held] == [("suppressed", run)]
    assert _refires(root) == []

    git(root, "merge", "-q", "--no-edit", "-X", "ours", "origin/main")
    assert upstream_behind.check(root, run, mutate=False).state == upstream_behind.AHEAD

    unlanded_ask.reset()
    acts = unlanded_ask.tick(root, now + 600)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert _refires(root) == [run]
    for sid in spool.list_pending(str(root)):
        header, payload = spool.read_entry(spool.entry_path(str(root), sid))
        text = json.dumps(header) + (payload.decode() if isinstance(payload, bytes) else str(payload))
        assert "ahead of and" not in text


def test_an_unanswerable_live_check_does_not_claim_the_ref_is_no_longer_diverged(world, monkeypatch) -> None:
    root, run, now = world
    monkeypatch.setattr(unlanded_ask, "_land_verdict", lambda main, rid: None)

    acts = unlanded_ask.tick(root, now)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    for sid in spool.list_pending(str(root)):
        header, payload = spool.read_entry(spool.entry_path(str(root), sid))
        text = json.dumps(header) + (payload.decode() if isinstance(payload, bytes) else str(payload))
        assert "no longer diverged" not in text


def test_a_gate_reply_composed_ahead_of_the_fire_bakes_no_land_ref_refusal(world) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    root, run, now = world
    head = git(root, "rev-parse", "HEAD")
    assert upstream_behind.check(root, run, mutate=False).state == upstream_behind.DIVERGED

    reply = ask_compose.compose_time_gate_reply(root.as_posix(), {"sizing_path": SIZING, "run_id": run, "writes": []}, sizing_rel=SIZING)

    text = json.dumps(reply)
    assert "ahead of and" not in text and "behind origin" not in text
    assert git(root, "rev-parse", "HEAD") == head


def test_the_fire_time_check_still_refuses_a_conflicting_ref_after_a_compose_time_gate(world) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    root, run, now = world
    ask_compose.compose_time_gate_reply(root.as_posix(), {"sizing_path": SIZING, "run_id": run, "writes": []}, sizing_rel=SIZING)

    live = upstream_behind.check(root, run, mutate=False)

    assert live.state == upstream_behind.DIVERGED and live.refusal
    with upstream_behind.deferred_to_fire():
        assert upstream_behind.check(root, run).state == upstream_behind.UNKNOWN
    assert upstream_behind.check(root, run, mutate=False).state == upstream_behind.DIVERGED
