"""The warm idle tick halts and notifies a `staged` run that stopped progressing, once, and leaves a
fresh, in-flight, non-staged or ancient run alone."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.warm import breadcrumb, idle, lifecycle, recovery_roots, server
from pathlib import Path


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return path


@pytest.fixture
def ctx(tmp_path: Path, repo, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({repo.resolve()}))
    yield server._ServerContext(
        name="pipe-stall", sid="sid-stall", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch):
    """Index, agent-in-flight and notification seams; `index` is the live run ids, `sent` the notices."""
    state = {"index": set(), "inflight": False}
    sent: list = []
    monkeypatch.setattr(
        staged_stall.live_run_index, "read", lambda root, ms, **kw: {r: frozenset() for r in state["index"]}
    )
    monkeypatch.setattr(staged_stall, "agent_in_flight", lambda session, cutoff, run_id=None, **_kw: state["inflight"])
    monkeypatch.setattr(staged_stall, "_notify", lambda target, text: sent.append((target, text)) or "handed-off")
    state["sent"] = sent
    return state


@pytest.fixture(autouse=True)
def _no_epochs(monkeypatch: pytest.MonkeyPatch):
    """A tmp checkout and fake session are born now; the epoch cases below set their own."""
    monkeypatch.setattr(staged_stall, "checkout_epoch", lambda root: None)
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: None)


def _run(repo, seams, run_id, *, stage: str = "staged", idle_s=None, session: str | None = "sess-1") -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rdir, stage, session_id=session)
    if session is None:
        stage_file = rdir / "run-stage.json"
        data = json.loads(stage_file.read_text(encoding="utf-8"))
        data["session_id"] = None
        stage_file.write_text(json.dumps(data), encoding="utf-8")
    if idle_s is not None:
        old = time.time() - idle_s
        for path in [rdir, *rdir.iterdir()]:
            os.utime(path, (old, old))
    seams["index"].add(run_id)
    return rdir


def _marker(rdir):
    return json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def test_stalled_staged_run_is_halted_and_notified_once(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-stalled", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    ctx._idle_tick()
    marker = _marker(rdir)
    assert marker["halted"] == staged_stall.HALT_STAGED_STALL
    assert "idle" in marker["reason"] and "staged run" in marker["reason"]
    assert len(seams["sent"]) == 1
    target, text = seams["sent"][0]
    assert target == "sess-1" and "run-stalled" in text
    ctx._idle_tick()
    assert len(seams["sent"]) == 1


def test_fresh_staged_run_is_left_alone(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-fresh", idle_s=staged_stall.STAGED_STALL_BOUND_SECS - 300)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_run_with_an_agent_in_flight_is_not_halted(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-busy", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    seams["inflight"] = True
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


@pytest.mark.parametrize("stage", ["minted", "landed"])
def test_run_not_at_staged_is_left_alone(ctx, repo, seams, stage) -> None:
    rdir = _run(repo, seams, "run-other", stage=stage, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_run_idle_past_the_horizon_is_history_not_halted(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-ancient", idle_s=staged_stall.STAGED_STALL_HORIZON_SECS + 3600)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_run_outside_the_live_index_is_ignored(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-unindexed", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    seams["index"].clear()
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_run_without_a_session_is_halted_without_a_notice(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-nosess", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300, session=None)
    ctx._idle_tick()
    assert (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def _fire_record(repo, run_id, *, state, pid=0, log_age_s=None, fire_id="f1") -> None:
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(repo / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"fire_id": fire_id, "run_id": run_id, "state": state, "pid": pid}
    if pid:
        from coordinator_core.ops.workflow_fire import fire as fire_mod

        record["pid_birth"] = fire_mod._pid_birth(pid)
    if log_age_s is not None:
        log = registry / f"{fire_id}.log"
        log.write_text("child stdout", encoding="utf-8")
        stamp = time.time() - log_age_s
        os.utime(log, (stamp, stamp))
        record["log_path"] = str(log)
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _silent(repo, seams, run_id):
    return _run(repo, seams, run_id, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)


def test_run_inside_an_attached_fire_is_not_halted(ctx, repo, seams) -> None:
    rdir = _silent(repo, seams, "run-nested")
    _fire_record(repo, "run-nested", state="running", pid=os.getpid())
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_run_whose_fire_stdout_is_fresh_is_not_halted(ctx, repo, seams) -> None:
    rdir = _silent(repo, seams, "run-stdout")
    _fire_record(repo, "run-stdout", state="exited", log_age_s=30)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_run_whose_fire_ended_and_went_silent_is_still_halted(ctx, repo, seams) -> None:
    rdir = _silent(repo, seams, "run-dead-fire")
    _fire_record(repo, "run-dead-fire", state="exited", log_age_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    _fire_record(repo, "run-other", state="running", pid=os.getpid(), fire_id="f2")
    ctx._idle_tick()
    assert (rdir / halted_run.HALTED_FILE).exists()


def test_scan_failure_never_escapes_the_tick(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(root, ms, **kw):
        raise RuntimeError("index broke")

    monkeypatch.setattr(staged_stall.live_run_index, "read", boom)
    ctx._idle_tick()


def _fire(repo, run_id, *, age_s: float = 0.0, with_agents: bool = True) -> Path:
    """A headless fire record plus journal and agent dirs, all stamped `age_s` seconds old."""
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(repo / ".git") / "workflow-fires"
    home = registry / "headless" / "fire1"
    (home / "agents" / "1").mkdir(parents=True, exist_ok=True)
    (home / "journal.jsonl").write_text("{}\n", encoding="utf-8")
    (registry / "fire1.json").write_text(
        json.dumps({"fire_id": "fire1", "run_id": run_id, "artifact_dir": str(home)}), encoding="utf-8"
    )
    old = time.time() - age_s
    for path in (home / "journal.jsonl", home / "agents" / "1", home / "agents"):
        os.utime(path, (old, old))
    return home


def test_run_with_a_progressing_fire_is_not_halted(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-fire", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    _fire(repo, "run-fire", age_s=5)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_run_with_a_silent_fire_is_still_halted(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-fire-dead", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    _fire(repo, "run-fire-dead", age_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    ctx._idle_tick()
    assert _marker(rdir)["halted"] == staged_stall.HALT_STAGED_STALL


def test_stall_halt_is_cleared_when_the_fire_progresses_afterwards(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-late", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    ctx._idle_tick()
    assert _marker(rdir)["status"] == halted_run.STATUS_HALTED
    marker_at = (rdir / halted_run.HALTED_FILE).stat().st_mtime
    home = _fire(repo, "run-late", age_s=0)
    os.utime(home / "agents" / "1", (marker_at + 5, marker_at + 5))
    seams["sent"].clear()
    ctx._idle_tick()
    marker = _marker(rdir)
    assert marker["status"] == halted_run.STATUS_RESUMED and marker[halted_run.STALL_CLEARED_FIELD]
    assert json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "staged"
    assert len(seams["sent"]) == 1 and "Do not resume or re-fire" in seams["sent"][0][1]
    ctx._idle_tick()
    assert len(seams["sent"]) == 1


def test_cleared_stall_is_live_not_terminal_or_halted(ctx, repo, seams) -> None:
    from coordinator_core.ops.dispatch_emit import run_terminality
    from coordinator_core.ops import warp_run_deliverable

    rdir = _run(repo, seams, "run-live", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    ctx._idle_tick()
    assert warp_run_deliverable._halted(repo, "run-live")
    marker_at = (rdir / halted_run.HALTED_FILE).stat().st_mtime
    home = _fire(repo, "run-live", age_s=0)
    os.utime(home / "journal.jsonl", (marker_at + 5, marker_at + 5))
    ctx._idle_tick()
    assert not warp_run_deliverable._halted(repo, "run-live")
    reply = run_terminality._classify_marker(repo, "run-live", _marker(rdir))
    assert reply["terminal"] is False and reply["resumable"] is False
    assert halted_run.mark_landed(rdir, "a" * 40)


def test_other_halt_kinds_are_never_cleared(repo) -> None:
    rdir = record_dir(repo, "run-other-halt")
    rdir.mkdir(parents=True)
    halted_run.write_halt_marker(rdir, halted="some_other_halt", sizing_rel=None)
    assert halted_run.mark_stall_cleared(rdir, {}) is False
    assert _marker(rdir)["status"] == halted_run.STATUS_HALTED


def _epoch_calls(monkeypatch) -> list[str]:
    calls: list[str] = []
    real = staged_stall.fire_progress_epoch
    monkeypatch.setattr(
        staged_stall, "fire_progress_epoch", lambda root, run_id: calls.append(run_id) or real(root, run_id)
    )
    return calls


def test_the_idle_tick_reads_fire_records_only_for_open_stalls(repo, seams, monkeypatch) -> None:
    calls = _epoch_calls(monkeypatch)
    for run_id, kind in (("run-usage", "usage_limit"), ("run-other", "some_other_halt")):
        rdir = _run(repo, seams, run_id)
        halted_run.write_halt_marker(rdir, halted=kind, sizing_rel=None)
    _run(repo, seams, "run-no-marker")
    stalled = _run(repo, seams, "run-stalled")
    halted_run.write_halt_marker(stalled, halted=staged_stall.HALT_STAGED_STALL, sizing_rel=None)
    staged_stall.clear_recovered(repo, time.time())
    assert calls == ["run-stalled"]


def test_a_cleared_stall_is_no_longer_open(repo, seams, monkeypatch) -> None:
    rdir = _run(repo, seams, "run-cleared")
    halted_run.write_halt_marker(rdir, halted=staged_stall.HALT_STAGED_STALL, sizing_rel=None)
    assert staged_stall._stall_open(rdir)
    assert halted_run.mark_stall_cleared(rdir, {})
    assert not staged_stall._stall_open(rdir)
    assert not staged_stall._stall_open(rdir / "absent")


def test_a_fire_record_is_parsed_once_until_it_changes(repo, monkeypatch) -> None:
    staged_stall._FIRE_RECORD_CACHE.clear()
    home = _fire(repo, "run-cached", age_s=0)
    record = home.parent.parent / "fire1.json"
    old = time.time() - 3600
    os.utime(record, (old, old))
    parsed: list[str] = []
    real = staged_stall.json.loads
    monkeypatch.setattr(staged_stall.json, "loads", lambda text, *a, **k: parsed.append(text) or real(text, *a, **k))
    for _ in range(3):
        assert [r["fire_id"] for _, r in staged_stall.fire_records_for_run(repo, "run-cached")] == ["fire1"]
    assert len(parsed) == 1
    record.write_text(json.dumps({"fire_id": "fire1", "run_id": "run-other"}), encoding="utf-8")
    os.utime(record, (old + 5, old + 5))
    assert staged_stall.fire_records_for_run(repo, "run-cached") == []
    assert len(parsed) == 2
    staged_stall._FIRE_RECORD_CACHE.clear()


def _refired_under_new_session(repo, seams, monkeypatch, *, new_session_progress: bool):
    rdir = _run(repo, seams, "run-refired", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300, session="sess-old")
    monkeypatch.setattr(
        staged_stall.live_run_index, "_run_records", lambda root, rid, shared: ({}, {"session_id": "sess-new"})
    )
    monkeypatch.setattr(
        staged_stall, "agent_in_flight", lambda session, cutoff, run_id=None, **_kw: new_session_progress and session == "sess-new"
    )
    return rdir


def test_stale_stage_session_with_progress_in_refire_session_is_not_halted(ctx, repo, seams, monkeypatch) -> None:
    rdir = _refired_under_new_session(repo, seams, monkeypatch, new_session_progress=True)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()


def test_stale_stage_session_without_progress_anywhere_is_still_halted(ctx, repo, seams, monkeypatch) -> None:
    rdir = _refired_under_new_session(repo, seams, monkeypatch, new_session_progress=False)
    ctx._idle_tick()
    assert _marker(rdir)["halted"] == staged_stall.HALT_STAGED_STALL


_REAL_AGENT_IN_FLIGHT = staged_stall.agent_in_flight
_DEAD = "warp-2026-11-26-witness-20261126T141019-d92576"
_OTHER = "warp-2026-11-26-peer-20261126T150000-aaaaaa"


@pytest.fixture
def session_journals(tmp_path: Path, seams, monkeypatch: pytest.MonkeyPatch):
    """The real `agent_in_flight` over a fake session dir; returns `write(name, text, age_s)`."""
    from coordinator_core.usage import run_locate

    root = tmp_path / "sessions" / "sess-1"
    monkeypatch.setattr(run_locate, "session_dir_for", lambda sid: root if sid == "sess-1" else None)
    monkeypatch.setattr(staged_stall, "agent_in_flight", _REAL_AGENT_IN_FLIGHT)
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: None)

    def write(name: str, text: str, age_s: float) -> None:
        wf = root / "subagents" / "workflows" / name
        wf.mkdir(parents=True, exist_ok=True)
        journal = wf / "journal.jsonl"
        journal.write_text(text, encoding="utf-8")
        stamp = time.time() - age_s
        os.utime(journal, (stamp, stamp))

    return write


def test_a_peer_runs_fresh_journal_does_not_keep_a_dead_run_alive(ctx, repo, seams, session_journals) -> None:
    rdir = _run(repo, seams, _DEAD, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    session_journals("wf_dead", json.dumps({"result": {"run_id": _DEAD}}), staged_stall.STAGED_STALL_BOUND_SECS + 300)
    session_journals("wf_peer", json.dumps({"result": {"run_id": _OTHER}}), 5)
    ctx._idle_tick()
    marker = _marker(rdir)
    assert marker["halted"] == staged_stall.HALT_STAGED_STALL and "worker gone" in marker["reason"]
    assert [(target, _DEAD in text) for target, text in seams["sent"]] == [("sess-1", True)]


def test_a_fresh_journal_naming_the_run_keeps_it_alive(ctx, repo, seams, session_journals) -> None:
    rdir = _run(repo, seams, _DEAD, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    session_journals("wf_live", json.dumps({"result": {"run_id": _DEAD}}), 5)
    session_journals("wf_peer", json.dumps({"result": {"run_id": _OTHER}}), 5)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_a_fresh_journal_naming_no_run_still_counts_as_progress(ctx, repo, seams, session_journals) -> None:
    rdir = _run(repo, seams, _DEAD, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    session_journals("wf_anon", '{"type":"launched"}\n', 5)
    ctx._idle_tick()
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert seams["sent"] == []


def test_an_id_quoted_in_a_peers_journal_does_not_count_as_progress_for_the_quoted_run(
    ctx, repo, seams, session_journals
) -> None:
    rdir = _run(repo, seams, _DEAD, idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    peer = {"result": {"run_id": _OTHER, "design_brief": f"{_DEAD} was halted"}}
    session_journals("wf_peer", json.dumps(peer), 5)
    ctx._idle_tick()
    assert _marker(rdir)["halted"] == staged_stall.HALT_STAGED_STALL


def _snapshot(rdir: Path) -> dict:
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(rdir.iterdir())}


def _track(repo: Path, *rel_paths: str) -> None:
    """A v2 git index naming `rel_paths` as tracked (header, then flags+path per entry)."""
    body = b"".join(b"\x00" * 60 + b"\x00\x10" + rel.encode() + b"\x00" for rel in rel_paths)
    (repo / ".git").mkdir(exist_ok=True)
    (repo / ".git" / "index").write_bytes(b"DIRC" + (2).to_bytes(4, "big") + len(rel_paths).to_bytes(4, "big") + body)


def test_a_run_whose_fire_predates_the_checkout_is_not_halted_and_its_dir_is_untouched(
    ctx, repo, seams, monkeypatch
) -> None:
    rdir = _run(repo, seams, "run-prior-clone", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 900)
    monkeypatch.setattr(staged_stall, "checkout_epoch", lambda root: time.time() - 60)
    before = _snapshot(rdir)
    ctx._idle_tick()
    assert _snapshot(rdir) == before
    assert seams["sent"] == []


def test_a_run_whose_fire_predates_its_driving_session_is_not_halted(ctx, repo, seams, monkeypatch) -> None:
    rdir = _run(repo, seams, "run-prior-session", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 900)
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: time.time() - 60)
    before = _snapshot(rdir)
    ctx._idle_tick()
    assert _snapshot(rdir) == before
    assert seams["sent"] == []


def test_a_stalled_run_born_inside_the_session_and_checkout_still_halts(ctx, repo, seams, monkeypatch) -> None:
    rdir = _run(repo, seams, "run-born-inside", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    born = time.time() - staged_stall.STAGED_STALL_BOUND_SECS - 3000
    monkeypatch.setattr(staged_stall, "checkout_epoch", lambda root: born)
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: born)
    ctx._idle_tick()
    assert _marker(rdir)["halted"] == staged_stall.HALT_STAGED_STALL


def test_a_run_dir_holding_a_tracked_file_is_never_written(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-tracked", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    (rdir / "plan.md").write_text("tracked body", encoding="utf-8")
    old = time.time() - staged_stall.STAGED_STALL_BOUND_SECS - 300
    os.utime(rdir / "plan.md", (old, old))
    _track(repo, f"{rdir.relative_to(repo).as_posix()}/plan.md")
    before = _snapshot(rdir)
    ctx._idle_tick()
    assert _snapshot(rdir) == before


def test_a_cleared_stall_on_a_tracked_run_dir_is_not_rewritten(ctx, repo, seams, monkeypatch) -> None:
    monkeypatch.setattr(staged_stall, "fire_progress_epoch", lambda root, run_id: time.time())
    rdir = _run(repo, seams, "run-tracked-halted", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    halted_run.write_halt_marker(
        rdir, halted=staged_stall.HALT_STAGED_STALL, sizing_rel=None, reason="stalled", marker_only=True
    )
    old = time.time() - 3600
    os.utime(rdir / halted_run.HALTED_FILE, (old, old))
    _track(repo, f"{rdir.relative_to(repo).as_posix()}/{halted_run.HALTED_FILE}")
    assert staged_stall.record_dir_tracked(repo, rdir) is True
    before = _snapshot(rdir)
    assert staged_stall.clear_recovered(repo, time.time()) == []
    assert _snapshot(rdir) == before
    (repo / ".git" / "index").unlink()
    assert staged_stall.clear_recovered(repo, time.time()) == ["run-tracked-halted"]


def test_an_index_naming_only_another_dir_leaves_the_run_halting(ctx, repo, seams) -> None:
    rdir = _run(repo, seams, "run-untracked", idle_s=staged_stall.STAGED_STALL_BOUND_SECS + 300)
    _track(repo, "state/warp/some-other-run/plan.md")
    assert staged_stall.record_dir_tracked(repo, rdir) is False
    ctx._idle_tick()
    assert _marker(rdir)["halted"] == staged_stall.HALT_STAGED_STALL


def _peers(session_journals, count: int) -> None:
    for i in range(count):
        session_journals(f"wf_peer{i:03d}", json.dumps({"result": {"run_id": _OTHER}}), 1 + i * 0.01)


def test_more_peer_journals_than_the_per_run_cap_do_not_hide_the_runs_own(session_journals) -> None:
    _peers(session_journals, staged_stall.MAX_JOURNALS_PER_RUN + 4)
    session_journals("wf_own", json.dumps({"result": {"run_id": _DEAD}}), 10)
    cutoff = time.time() - 60
    assert staged_stall.agent_in_flight("sess-1", cutoff, run_id=_DEAD) is True
    assert staged_stall.agent_in_flight("sess-1", cutoff, run_id="warp-2026-11-26-nobody-20261126T000000-bbbbbb") is False


def test_a_run_journal_beyond_the_scan_cap_is_not_found(session_journals) -> None:
    _peers(session_journals, staged_stall.MAX_JOURNALS_SCANNED)
    session_journals("wf_own", json.dumps({"result": {"run_id": _DEAD}}), 10)
    assert staged_stall.agent_in_flight("sess-1", time.time() - 60, run_id=_DEAD) is False


def test_an_unowned_journal_older_than_since_does_not_count(session_journals) -> None:
    session_journals("wf_anon", '{"type":"launched"}\n', 30)
    cutoff = time.time() - 60
    assert staged_stall.agent_in_flight("sess-1", cutoff, run_id=_DEAD, since=time.time() - 10) is False
    assert staged_stall.agent_in_flight("sess-1", cutoff, run_id=_DEAD, since=time.time() - 120) is True
