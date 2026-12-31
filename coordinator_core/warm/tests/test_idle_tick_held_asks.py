"""The warm idle tick releases held asks and retries owed fires with no session or request, and keeps the server alive while any exist."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import blocker_check
from coordinator_core.warm import breadcrumb, idle, lifecycle, server

BLOCKER = {"kind": "run_end", "ref": "ask-20261104T090000-aaaaaa"}


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "served"
    path.mkdir()
    return path


@pytest.fixture
def gate(monkeypatch):
    state = {"state": blocker_check.LIVE}
    monkeypatch.setattr(blocker_check, "evaluate", lambda root, blocker: blocker_check.Verdict(state["state"], {}))
    monkeypatch.setattr(drain, "_refresh_commits_in_background", lambda root: None)
    return state


def _hold(repo, n=1):
    payload = {"session_id": "s", "tool_use_id": f"tu{n}", "tool_input": {"name": "ask", "args": {"ask": f"a{n}"}}}
    return held.hold(repo, payload, [BLOCKER], session_id="s", tool_use_id=f"tu{n}")


def test_the_tick_is_idle_with_no_held_or_owed_entry(repo, gate):
    kicked: list = []
    assert drain.held_tick([repo], kicked.append) is False and kicked == []


def test_a_held_entry_keeps_the_server_alive_and_kicks_only_once_its_blocker_clears(repo, gate):
    _hold(repo)
    kicked: list = []
    assert drain.held_tick([repo], kicked.append) is True and kicked == []
    gate["state"] = blocker_check.CLEARED
    assert drain.held_tick([repo], kicked.append) is True and kicked == [repo]


def test_the_commit_refresh_thread_starts_only_when_a_commit_landed_blocker_exists(repo, gate, monkeypatch):
    started: list = []
    monkeypatch.setattr(drain, "_refresh_commits_in_background", started.append)
    _hold(repo)
    drain.held_tick([repo], lambda r: None)
    assert started == []
    payload = {"session_id": "s", "tool_use_id": "tuc", "tool_input": {"name": "ask", "args": {"ask": "commit-held"}}}
    held.hold(repo, payload, [{"kind": "commit_landed", "ref": "pkg/mod.py"}], session_id="s", tool_use_id="tuc")
    drain.held_tick([repo], lambda r: None)
    assert started == [str(repo)]


def test_an_unstarted_stage_wait_record_naming_a_commit_landed_blocker_starts_the_refresh(repo, gate, monkeypatch):
    import json

    from coordinator_core.ops.dispatch_emit import stage_wait

    started: list = []
    monkeypatch.setattr(drain, "_refresh_commits_in_background", started.append)
    git_setup.run(
        ["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    directory = stage_wait._wait_dir(repo)
    assert directory is not None
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "ask-20261104T090000-bbbbbb.json").write_text(
        json.dumps({"typed_blockers": [{"kind": "commit_landed", "ref": "pkg/mod.py"}]}), encoding="utf-8"
    )
    drain.held_tick([repo], lambda r: None)
    assert started == [str(repo)]


def test_a_dead_blocker_hold_does_not_keep_the_server_alive_or_kick(repo, gate):
    _hold(repo)
    gate["state"] = blocker_check.DEAD
    kicked: list = []
    assert drain.held_tick([repo], kicked.append) is False and kicked == []


def test_a_fire_retry_kicks_only_when_due_and_keeps_the_server_alive_until_it_lands(repo, gate):
    kicked: list = []
    now = time.time()
    drain._owe_fire(str(repo), "abc", now + 100.0)
    assert drain.held_tick([repo], kicked.append, now=now) is True and kicked == []
    assert drain.held_tick([repo], kicked.append, now=now + 101.0) is True and kicked == [repo]
    drain._clear_owed_fire(str(repo), "abc")
    assert drain.held_tick([repo], kicked.append, now=now + 101.0) is False


def test_a_ready_entry_waiting_out_its_backoff_is_not_kicked(repo, gate):
    sid = _hold(repo)
    gate["state"] = blocker_check.CLEARED
    path = record.entry_path(str(repo), sid)
    header, payload = record.read_entry(path)
    now = time.time()
    drain._rewrite(path, {**header, "next_attempt_at": now + 60.0}, payload)
    kicked: list = []
    assert drain.held_tick([repo], kicked.append, now=now) is True and kicked == []
    assert drain.held_tick([repo], kicked.append, now=now + 61.0) is True and kicked == [repo]


def test_a_tick_over_fifty_held_entries_spawns_nothing_and_stays_under_fifty_ms(repo, gate, monkeypatch):
    for n in range(50):
        _hold(repo, n)

    def forbidden(*args, **kwargs):
        raise AssertionError("the held tick spawned a process")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    began = time.process_time()
    assert drain.held_tick([repo], lambda r: None) is True
    assert time.process_time() - began < 0.05


def test_the_tick_refreshes_the_commit_cache_in_the_background_once_per_repo(repo, monkeypatch):
    seen: list = []
    monkeypatch.setattr(drain, "_refresh_commits_in_background", seen.append)
    payload = {"session_id": "s", "tool_use_id": "tuc", "tool_input": {"name": "ask", "args": {"ask": "commit-held"}}}
    held.hold(repo, payload, [{"kind": "commit_landed", "ref": "pkg/mod.py"}], session_id="s", tool_use_id="tuc")
    drain.held_tick([repo], lambda r: None)
    assert seen == [str(repo)]


def _register_idle_repo(repo, monkeypatch):
    from coordinator_core.warm import recovery_roots

    (repo / ".git").mkdir(exist_ok=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({repo}))


def test_a_forced_trigger_drains_without_a_newer_pending_entry_and_an_unforced_one_does_not(repo, monkeypatch):
    _register_idle_repo(repo, monkeypatch)
    drained: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: drained.append(root))
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    trigger = server._DrainTrigger()
    trigger.maybe_drain(repo)
    assert len(drained) == 1
    trigger.maybe_drain(repo)
    assert len(drained) == 1
    trigger.maybe_drain(repo, force=True)
    assert len(drained) == 2


@pytest.fixture
def ctx(tmp_path: Path, repo, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    yield server._ServerContext(name="pipe-held", sid="sid-held", version_state=_FakeVersionState(), engine_root=tmp_path)
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def test_the_server_idle_tick_runs_the_held_tick_marks_activity_and_forces_the_drain(ctx, repo, monkeypatch):
    marks: list = []
    forced: list = []
    monkeypatch.setattr(idle, "mark_invocation", lambda: marks.append(1))
    monkeypatch.setattr(ctx._drain_trigger, "maybe_drain", lambda root, **kw: forced.append((root, kw)))
    monkeypatch.setattr(drain, "held_tick", lambda repos, kick: kick(Path("r")) or True)
    ctx._idle_tick()
    assert forced == [(Path("r"), {"force": True})] and marks


EXAMPLE_GAME_REPO_BLOCKER = "ask-20261202T003000-6390e4"
SIZING_REL = "state/sizings/owner.yaml"


def _blocker_halt(repo: Path, halted: str, status: str = "halted") -> None:
    run_dir = repo / "state" / "warp" / EXAMPLE_GAME_REPO_BLOCKER
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text("{}", encoding="utf-8")
    (run_dir / "halted.json").write_text(
        '{"status": "%s", "halted": "%s", "sizing_rel": "%s"}' % (status, halted, SIZING_REL), encoding="utf-8"
    )


def _held_on_blocker_end(repo: Path) -> None:
    payload = {"session_id": "s", "tool_use_id": "tu", "tool_input": {"name": "ask", "args": {"ask": "a"}}}
    held.hold(
        repo, payload, [{"kind": "run_end", "ref": EXAMPLE_GAME_REPO_BLOCKER}],
        session_id="s", tool_use_id="tu", on_blocker_dead="proceed",
    )


@pytest.mark.parametrize(
    ("halted", "status", "drains"),
    [("cancelled", "halted", 1), ("", "superseded", 1), ("", "closed", 1), ("commit", "halted", 0)],
)
def test_the_idle_tick_drains_a_held_entry_whose_blocker_halted_terminally_with_a_stale_mtime(
    ctx, repo, monkeypatch, halted, status, drains
):
    _register_idle_repo(repo, monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "settings"))
    monkeypatch.setattr(drain, "_refresh_commits_in_background", lambda root: None)
    _held_on_blocker_end(repo)
    _blocker_halt(repo, halted, status)
    drained: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: drained.append(root))
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    trigger = ctx._drain_trigger
    trigger.maybe_drain(repo)
    assert len(drained) == 1
    entry_mtime = max(trigger._newest_pending(repo), 0.0)
    assert entry_mtime > 0.0
    assert trigger._last_end[str(repo)] >= entry_mtime
    drained.clear()
    ctx._idle_tick()
    assert len(drained) == drains


def test_server_idle_tick_filters_recovery_but_preserves_completion_discovery(ctx, repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import pending_oracle, staged_stall, stranded_wait
    from coordinator_core.ops.workflow_fire import completion

    _register_idle_repo(repo, monkeypatch)
    foreign = tmp_path / "foreign"
    (foreign / ".git").mkdir(parents=True)
    (foreign / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    served = [repo, foreign]
    monkeypatch.setattr(ctx, "served_repos", lambda: served)
    monkeypatch.setattr(server._push_cadence(), "registry_sweep_repos", list)
    seen = {}

    def record(label):
        return lambda roots, *_, **__: seen.update({label: list(roots)}) or False

    monkeypatch.setattr(ctx._drain_trigger, "maintain_fire_owners", record("owners"))
    monkeypatch.setattr(staged_stall, "on_idle_tick", record("stalls"))
    monkeypatch.setattr(stranded_wait, "on_idle_tick", record("stranded"))
    monkeypatch.setattr(pending_oracle, "on_idle_tick", record("pending"))
    monkeypatch.setattr(drain, "held_tick", record("held"))
    monkeypatch.setattr(completion, "on_idle_tick", record("completion"))
    ctx._idle_tick()
    assert seen == {
        "owners": [repo], "stalls": [repo], "stranded": [repo],
        "pending": [repo], "held": [repo], "completion": served,
    }
