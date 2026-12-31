"""A halted-diverged run is checked once at halt; later idle ticks spawn no git until the land ref's state key moves."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_run, stranded_wait, unlanded_ask, upstream_behind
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
    commit(root, "o1", "conflicting local edit")
    commit(root, "l2")
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text(f"status: routed\nplan: \"{PLAN}\"\n", encoding="utf-8")
    (root / PLAN).parent.mkdir(parents=True)
    (root / PLAN).write_text("# Plan\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "state")
    commit(root, "l3")

    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.session import liveness

    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (False, "host-gone"))
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status="delivered"))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    monkeypatch.setattr(unlanded_ask, "_chain_owner", lambda r, s: None)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda r: [])
    upstream_behind._MEMO.clear()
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
        halted_run.HALT_WRITER_FIELD: box_registry.ensure_identity(),
    }), encoding="utf-8")
    return root, run, now


def _spies(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls = {"git": [], "remedy": 0, "hunks": 0, "check": 0}
    real_git, real_remedy, real_hunks, real_check = (
        upstream_behind._git, upstream_behind.diverged_remedy, co_tenant_owner.peer_hunk_runs, upstream_behind.check,
    )
    monkeypatch.setattr(upstream_behind, "_git", lambda root, args, **k: calls["git"].append(args) or real_git(root, args, **k))
    monkeypatch.setattr(upstream_behind, "diverged_remedy", lambda *a, **k: calls.__setitem__("remedy", calls["remedy"] + 1) or real_remedy(*a, **k))
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *a, **k: calls.__setitem__("hunks", calls["hunks"] + 1) or real_hunks(*a, **k))
    monkeypatch.setattr(upstream_behind, "check", lambda *a, **k: calls.__setitem__("check", calls["check"] + 1) or real_check(*a, **k))
    return calls


def _tick(root: Path, now: float, n: int) -> list:
    return unlanded_ask.tick(root, now + n * (unlanded_ask.TICK_INTERVAL_S + 1))


def test_idle_ticks_after_the_halt_pass_spawn_no_git_and_keep_the_suppression(world, monkeypatch) -> None:
    root, run, now = world
    first = _tick(root, now, 0)
    assert [(a["action"], a["run_id"]) for a in first] == [("suppressed", run)]
    calls = _spies(monkeypatch)

    for n in (1, 2):
        acts = _tick(root, now, n)
        assert [(a["action"], a["run_id"]) for a in acts] == [("suppressed", run)]

    assert calls == {"git": [], "remedy": 0, "hunks": 0, "check": 0}
    record = next(iter(unlanded_ask._repos.values())).sizings[Path(SIZING).stem]["suppressed"]
    assert record["remedy"] and record["state_key"]


def test_the_halt_pass_checks_the_run_at_most_once(world, monkeypatch) -> None:
    root, run, now = world
    calls = _spies(monkeypatch)
    _tick(root, now, 0)
    assert calls["check"] == 1
    assert 1 <= calls["remedy"] <= 2


def test_a_moved_head_rechecks_exactly_once_then_stays_quiet(world, monkeypatch) -> None:
    root, run, now = world
    _tick(root, now, 0)
    commit(root, "l4")
    calls = _spies(monkeypatch)

    assert [a["action"] for a in _tick(root, now, 1)] == ["suppressed"]
    assert calls["check"] == 1
    remedies = calls["remedy"]
    assert 1 <= remedies <= 2

    assert [a["action"] for a in _tick(root, now, 2)] == ["suppressed"]
    assert calls["check"] == 1
    assert calls["remedy"] == remedies


def test_a_land_ref_no_longer_diverged_clears_the_suppression_and_refires(world) -> None:
    root, run, now = world
    _tick(root, now, 0)
    git(root, "merge", "-q", "--no-edit", "-X", "ours", "origin/main")

    acts = _tick(root, now, 1)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert "suppressed" not in next(iter(unlanded_ask._repos.values())).sizings.get(Path(SIZING).stem, {})


def test_stranded_wait_idle_tick_is_the_production_entry(world, monkeypatch) -> None:
    root, run, now = world
    monkeypatch.setattr(stranded_wait, "_roster", lambda served, registered: [root])
    monkeypatch.setattr(stranded_wait, "sweep", lambda *a, **k: False)
    monkeypatch.setattr(stranded_wait, "automatic_recovery_held", lambda r: False)
    calls = None
    for n in range(3):
        stranded_wait.on_idle_tick([root], now + n * (unlanded_ask.TICK_INTERVAL_S + 1))
        if n == 0:
            calls = _spies(monkeypatch)
    assert calls == {"git": [], "remedy": 0, "hunks": 0, "check": 0}


def test_repeat_ticks_list_no_run_dir_while_the_dirs_are_unchanged(world, monkeypatch) -> None:
    import os

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    root, run, now = world
    _tick(root, now, 0)
    bases = {str(root / RECORD_DIR_ROOT), str(root / RUN_DIR_ROOT)}
    listed: list = []
    real_scandir, real_listdir = os.scandir, os.listdir
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(str(p)) or real_scandir(p))
    monkeypatch.setattr(os, "listdir", lambda p=".": listed.append(str(p)) or real_listdir(p))

    assert [a["action"] for a in _tick(root, now, 1)] == ["suppressed"]
    assert [a["action"] for a in _tick(root, now, 2)] == ["suppressed"]
    assert not [p for p in listed if p in bases]

    (root / RECORD_DIR_ROOT / "ask-20990101T000000-bbbbbb").mkdir()
    _tick(root, now, 3)
    assert [p for p in listed if p in bases]
