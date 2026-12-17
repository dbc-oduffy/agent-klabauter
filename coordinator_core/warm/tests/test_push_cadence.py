
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.warm import idle, lifecycle, push_cadence, server


@pytest.fixture(autouse=True)
def _reset_state():
    push_cadence.reset_cadence_for_test()
    lifecycle.reset_shutdown_guard_for_test()
    lifecycle.reset_final_sweep_hook_for_test()
    idle.reset_idle_clock_for_test()
    yield
    push_cadence.reset_cadence_for_test()
    lifecycle.reset_shutdown_guard_for_test()
    lifecycle.reset_final_sweep_hook_for_test()
    idle.reset_idle_clock_for_test()


def _repo(tmp_path, name: str = "repo"):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
    return root


class _FakeVersionState:
    def __init__(self, *, skewed: bool = False, server_sha: str = "deadbeef") -> None:
        self._skewed = skewed
        self.server_sha = server_sha

    def is_skewed(self, client_token: str) -> bool:
        return self._skewed

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


def _make_context():
    return server._ServerContext(name="test", sid="sid", version_state=_FakeVersionState())


@pytest.fixture(autouse=True)
def _author_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")


def _job(monkeypatch: pytest.MonkeyPatch, state=None, **fields) -> list:
    """Stub the sweep's job seam: `read_push_job` returns a record in `state` bound to the repo's HEAD
    (None when `state` is None) and `launch_push_job` records each launch. Returns the launch list."""
    launches: list = []

    def _read(root):
        if state is None:
            return None
        return {"state": state, "sha": push_cadence.head_sha(root), "updated_at": 1.0, **fields}

    monkeypatch.setattr(push_cadence, "read_push_job", _read)
    monkeypatch.setattr(push_cadence, "launch_push_job", lambda root: launches.append(root) or "launching")
    monkeypatch.setattr(push_cadence, "_consume_job", lambda root, job: launches.append(("consumed", job["state"])))
    return launches

def test_on_idle_tick_seeds_first_tick_then_waits_for_interval() -> None:
    fake_now = [0.0]
    calls = []

    def _fake_sweep(repos, **kwargs) -> None:
        calls.append(list(repos))

    ran_first = push_cadence.on_idle_tick(
        served_repos=lambda: ["r"],
        clock=lambda: fake_now[0],
        interval_secs=600.0,
        sweep_fn=_fake_sweep,
    )
    assert ran_first is False
    assert calls == []

    fake_now[0] = 300.0
    ran_second = push_cadence.on_idle_tick(
        served_repos=lambda: ["r"],
        clock=lambda: fake_now[0],
        interval_secs=600.0,
        sweep_fn=_fake_sweep,
    )
    assert ran_second is False
    assert calls == []


def test_on_idle_tick_fires_once_interval_has_elapsed() -> None:
    fake_now = [0.0]
    calls = []

    def _fake_sweep(repos, **kwargs) -> None:
        calls.append(list(repos))

    push_cadence.on_idle_tick(
        served_repos=lambda: ["r"],
        clock=lambda: fake_now[0],
        interval_secs=600.0,
        sweep_fn=_fake_sweep,
    )
    fake_now[0] = 601.0
    ran = push_cadence.on_idle_tick(
        served_repos=lambda: ["r"],
        clock=lambda: fake_now[0],
        interval_secs=600.0,
        sweep_fn=_fake_sweep,
    )
    assert ran is True
    assert calls == [["r"]]


def test_push_cadence_interval_is_strictly_under_idle_deadline() -> None:
    assert push_cadence.PUSH_CADENCE_INTERVAL_SECS < idle.DEFAULT_IDLE_MINUTES * 60.0


def test_begin_shutdown_runs_registered_final_sweep_hook() -> None:
    calls = []
    lifecycle.set_final_sweep_hook(lambda: calls.append("swept"))

    order = []
    lifecycle.begin_shutdown(
        close_listener=lambda: order.append("close"),
        in_flight_count=lambda: 0,
        ctx_shutdown=lambda: order.append("ctx_shutdown"),
        exit_fn=lambda code: order.append(("exit_fn", code)),
    )

    assert calls == ["swept"]
    assert order.index("ctx_shutdown") < order.index(("exit_fn", 0))


def test_drain_and_exit_also_runs_the_final_sweep_hook() -> None:
    calls = []
    lifecycle.set_final_sweep_hook(lambda: calls.append("swept"))

    lifecycle.drain_and_exit(
        in_flight_count=lambda: 0,
        ctx_shutdown=lambda: None,
        exit_fn=lambda code: None,
    )

    assert calls == ["swept"]


def test_no_hook_registered_is_a_silent_no_op() -> None:
    result = lifecycle.begin_shutdown(
        close_listener=lambda: None,
        in_flight_count=lambda: 0,
        ctx_shutdown=lambda: None,
        exit_fn=lambda code: None,
    )
    assert result is True


def test_final_sweep_hook_exception_never_blocks_exit_fn() -> None:
    order = []

    def _raising_hook():
        raise RuntimeError("sweep blew up")

    lifecycle.set_final_sweep_hook(_raising_hook)
    lifecycle.begin_shutdown(
        close_listener=lambda: None,
        in_flight_count=lambda: 0,
        ctx_shutdown=lambda: None,
        exit_fn=lambda code: order.append(code),
    )
    assert order == [0]


def test_idle_tick_runs_cadence_only_when_should_demote_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context()
    sweep_calls = []
    monkeypatch.setattr(
        push_cadence, "on_idle_tick", lambda **kwargs: sweep_calls.append(1) or True
    )
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: True)

    def _fake_demote_if_idle(**kwargs):
        raise SystemExit(0)

    monkeypatch.setattr(idle, "demote_if_idle", _fake_demote_if_idle)

    with pytest.raises(SystemExit):
        ctx._idle_tick()
    assert sweep_calls == []


def _set_head(root: Path, sha: str) -> None:
    (root / ".git" / "HEAD").write_text("ref: refs/heads/work/x\n", encoding="utf-8")
    ref = root / ".git" / "refs" / "heads" / "work" / "x"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(sha + "\n", encoding="utf-8")


def test_cold_process_commit_is_swept_by_the_due_arm_through_the_idle_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _set_head(repo, "a" * 40)
    now = [0.0]
    sweeps = []

    def _fake_sweep(repos, **kwargs) -> None:
        sweeps.append((list(repos), kwargs.get("due_only", False)))

    def _tick() -> None:
        push_cadence.on_idle_tick(
            served_repos=lambda: [repo],
            clock=lambda: now[0],
            interval_secs=600.0,
            sweep_fn=_fake_sweep,
        )

    _tick()
    assert sweeps == []

    now[0] = 20.0
    _tick()
    assert sweeps == []

    _set_head(repo, "b" * 40)
    now[0] = 40.0
    _tick()
    assert sweeps == [([repo], True)]


def test_head_scan_is_throttled_and_never_marks_an_unmoved_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_head(repo, "a" * 40)
    assert push_cadence.mark_moved_heads([repo], clock=lambda: 0.0) == []
    _set_head(repo, "b" * 40)
    assert push_cadence.mark_moved_heads([repo], clock=lambda: 1.0) == []
    assert push_cadence.mark_moved_heads([repo], clock=lambda: 20.0) == [repo]
    assert push_cadence.mark_moved_heads([repo], clock=lambda: 40.0) == []


def _all_ahead(monkeypatch) -> None:
    monkeypatch.setattr(push_cadence, "is_ahead", lambda root: True)


def test_every_default_ceiling_repo_is_admitted_whatever_the_clock_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    swept = []
    monkeypatch.setattr(push_cadence, "_sweep_one", lambda root: swept.append(root.name))
    _all_ahead(monkeypatch)
    repos = [_repo(tmp_path, "a"), _repo(tmp_path, "b"), _repo(tmp_path, "c")]
    clock_values = iter([0.0, 10.0, 999.0])

    push_cadence.sweep_repos(
        repos, total_ceiling_secs=50.0, clock=lambda: next(clock_values, 999.0)
    )

    assert sorted(swept) == ["a", "b", "c"]


def test_second_concurrent_sweeper_declines(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    live_pid = os_getpid()
    first = push_cadence._acquire_sweep_lock(repo, now=1000.0, pid=live_pid)
    assert first is True

    second = push_cadence._acquire_sweep_lock(repo, now=1000.5, pid=live_pid + 1)
    assert second is False


def test_stale_holder_is_taken_over(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    lock_path = push_cadence._sweep_lock_path(repo)
    lock_path.write_text(
        json.dumps({"holder_pid": 999999999, "hold_until": 1.0}), encoding="utf-8"
    )

    acquired = push_cadence._acquire_sweep_lock(repo, now=2.0, pid=os_getpid())
    assert acquired is True


def os_getpid() -> int:
    import os

    return os.getpid()


def test_release_only_removes_own_record(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert push_cadence._acquire_sweep_lock(repo, now=1.0, pid=111) is True
    push_cadence._release_sweep_lock(repo, pid=222)
    assert push_cadence._sweep_lock_path(repo).exists()
    push_cadence._release_sweep_lock(repo, pid=111)
    assert not push_cadence._sweep_lock_path(repo).exists()


def test_sweep_repos_touches_only_the_served_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served = _repo(tmp_path, "served")
    unserved_marker = _job(monkeypatch)
    _all_ahead(monkeypatch)

    push_cadence.sweep_repos([served])

    assert unserved_marker == [served]


def test_server_context_served_repos_reflects_only_recorded_repos(tmp_path: Path) -> None:
    ctx = _make_context()
    assert ctx.served_repos() == []
    repo_a = tmp_path / "a"
    ctx.record_served_repo(repo_a)
    assert ctx.served_repos() == [repo_a]
    ctx.record_served_repo(repo_a)
    assert ctx.served_repos() == [repo_a]


def test_failed_push_feeds_the_failure_detector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/2026-08-30")

    _job(monkeypatch, "failed", last_stderr="git push: non-fast-forward", attempt=3)

    logged = []
    monkeypatch.setattr(
        push_cadence,
        "log_failure",
        lambda repo_root, branch, route, err_class, attempts, first_err, stderr_text, unconfirmed=None: logged.append(
            (repo_root, branch, route, err_class, attempts, first_err, unconfirmed)
        ),
    )

    assert push_cadence._sweep_one(repo) == "failed"

    assert len(logged) == 1
    repo_root, branch, route, err_class, attempts, first_err, unconfirmed = logged[0]
    assert branch == "work/x/2026-08-30"
    assert route == "cadence-sweep"
    assert err_class == "sweep-failed"
    assert "non-fast-forward" in first_err
    assert attempts == 3
    assert unconfirmed is False


def test_sweep_feed_reports_the_outcomes_own_attempt_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/2026-08-30")

    seen = []
    monkeypatch.setattr(
        push_cadence,
        "log_failure",
        lambda *a, **kw: seen.append(a[4]),
    )

    for reported in (1, 2, 3, None):
        _job(monkeypatch, "queued", last_stderr="git push: timed out", attempt=reported)
        push_cadence._sweep_one(repo)

    assert seen == [1, 2, 3, None]


def test_sweep_one_launches_the_detached_job_and_never_pushes_inline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep only reads and launches: the push (and its network budget) lives in the detached job."""
    repo = _repo(tmp_path)
    launches = _job(monkeypatch)
    monkeypatch.setattr(
        push_cadence, "push_outstanding", lambda *a, **kw: pytest.fail("the sweep pushed inline")
    )

    assert push_cadence._sweep_one(repo) == "in_flight"

    assert launches == [repo]


def test_spawn_failure_is_a_failed_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    _job(monkeypatch)
    monkeypatch.setattr(push_cadence, "launch_push_job", lambda root: "failed")
    assert push_cadence._sweep_one(repo) == "failed"


def test_a_push_longer_than_the_sweep_ceiling_still_starts_for_every_ahead_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    swept = []
    monkeypatch.setattr(push_cadence, "_sweep_one", lambda root: swept.append(root.name))
    _all_ahead(monkeypatch)
    repos = [_repo(tmp_path, n) for n in ("a", "b", "c", "d")]

    push_cadence.sweep_repos(
        repos, total_ceiling_secs=10.0, per_repo_budget_secs=6.0, clock=lambda: 0.0
    )

    assert sorted(swept) == ["a", "b", "c", "d"]


def test_an_unreached_extended_repo_keeps_its_old_key_and_leads_the_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    swept = []
    monkeypatch.setattr(push_cadence, "_sweep_one", lambda root: swept.append(root.name))
    _all_ahead(monkeypatch)
    keys = {"a": 1.0, "b": 2.0, "c": 3.0}
    monkeypatch.setattr(push_cadence, "since_pushed_key", lambda root: keys[root.name])
    monkeypatch.setattr(
        push_cadence,
        "resolve_push_ceiling",
        lambda root, *, default_secs: 100.0 if root.name in ("a", "b") else default_secs,
    )
    repos = [_repo(tmp_path, n) for n in ("a", "b", "c")]

    push_cadence.sweep_repos(repos, allow_extended_first=True, clock=lambda: 0.0)
    assert sorted(swept) == ["a", "c"]  # "b" is the second extended repo
    swept.clear()
    keys["a"] = 9.0  # a's push landed, so the remote just heard from it
    push_cadence.sweep_repos(repos, allow_extended_first=True, clock=lambda: 0.0)
    assert sorted(swept) == ["b", "c"]


def test_default_push_ceiling_fits_inside_both_sweep_ceilings() -> None:
    # Admission no longer consults the sweep ceiling; the occupancy bound holds
    # only while a default-ceiling push fits inside it.
    assert push_cadence.CADENCE_PUSH_RETRY_BUDGET_SECS <= push_cadence.EXIT_SWEEP_CEILING_SECS
    assert push_cadence.EXIT_SWEEP_CEILING_SECS <= push_cadence.SWEEP_TOTAL_CEILING_SECS


def test_exit_sweep_ceiling_secs_stays_tighter_than_the_idle_ceiling() -> None:
    assert push_cadence.EXIT_SWEEP_CEILING_SECS < push_cadence.SWEEP_TOTAL_CEILING_SECS


def test_sweep_lock_hold_secs_is_keyed_to_the_largest_per_repo_ceiling() -> None:
    """`_SWEEP_LOCK_HOLD_SECS` must cover the largest push a sweep can admit --
    a repo configured up to `PUSH_CEILING_MAX_SECS` -- plus a bounded margin, so
    the lock never expires under a push still in flight."""
    assert push_cadence._SWEEP_LOCK_HOLD_SECS == push_cadence.PUSH_CEILING_MAX_SECS + 10.0


# ---------------------------------------------------------------------------
# P052-C6 (docs/plans/2026-09-10-push-cadence-hang-detection-over-elapsed-
# timeout.md): the mechanical relationship guard pinning C5's arm-B
# derivation of the four enumerated constants -- a docstring alone does not
# discharge AC6, a test asserting the exact formula does. Arm B was
# selected (docs/research/2026-09-10-git-push-progress-stall-measurement.md):
# `CADENCE_PUSH_RETRY_BUDGET_SECS` is RETAINED as the fallback rather than
# retired, and `SWEEP_TOTAL_CEILING_SECS`/`EXIT_SWEEP_CEILING_SECS` are both
# re-derived off it (this module's own docstrings for each constant name
# the exact offsets pinned here).
# ---------------------------------------------------------------------------


def test_sweep_total_ceiling_secs_is_cadence_budget_plus_its_named_margin() -> None:
    """`SWEEP_TOTAL_CEILING_SECS` = `CADENCE_PUSH_RETRY_BUDGET_SECS` + 2.0 --
    the one-repo-per-tick sizing this module's own docstring derives (2.0s
    covering the sweep's own per-repo overhead beyond the push itself)."""
    assert (
        push_cadence.SWEEP_TOTAL_CEILING_SECS
        == push_cadence.CADENCE_PUSH_RETRY_BUDGET_SECS + 2.0
    )


def test_exit_sweep_ceiling_secs_is_cadence_budget_plus_its_named_margin() -> None:
    """`EXIT_SWEEP_CEILING_SECS` = `CADENCE_PUSH_RETRY_BUDGET_SECS` + 1.0 --
    strictly under `SWEEP_TOTAL_CEILING_SECS`'s own +2.0 margin, per that
    constant's own docstring (exit-path latency is the more sensitive of
    the two)."""
    assert (
        push_cadence.EXIT_SWEEP_CEILING_SECS
        == push_cadence.CADENCE_PUSH_RETRY_BUDGET_SECS + 1.0
    )


def test_cadence_push_retry_budget_secs_was_not_retired() -> None:
    """Arm B's negative spec: unlike arm A, `CADENCE_PUSH_RETRY_BUDGET_SECS`
    survives as the fallback bound rather than being retired outright, and
    every constant re-derived off it still imports it live rather than a
    frozen copy of its old value."""
    from coordinator_core.ops.ceremony.push import CADENCE_PUSH_RETRY_BUDGET_SECS

    assert push_cadence.CADENCE_PUSH_RETRY_BUDGET_SECS is CADENCE_PUSH_RETRY_BUDGET_SECS
    assert push_cadence.CADENCE_PUSH_RETRY_BUDGET_SECS > 0


def test_successful_push_does_not_feed_the_failure_detector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)

    _job(monkeypatch, "pushed")

    logged = []
    monkeypatch.setattr(
        push_cadence,
        "log_failure",
        lambda *a, **kw: logged.append(1),
    )

    assert push_cadence._sweep_one(repo) == "pushed"

    assert logged == []


def _fresh_branch_repo(tmp_path, *, head="a" * 40, remote_ref_sha="a" * 40, branch_upstream: bool = False):
    repo = tmp_path / "repo"
    (repo / ".git" / "refs" / "remotes" / "origin").mkdir(parents=True)
    (repo / ".git" / "refs" / "remotes" / "origin" / "main").write_text(remote_ref_sha + "\n")
    (repo / ".git" / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
    if branch_upstream:
        d = repo / ".git" / "refs" / "remotes" / "origin" / "work" / "x"
        d.mkdir(parents=True)
        (d / "day").write_text(head + "\n")
    return repo


def test_sweep_is_silent_noop_on_fresh_branch_with_no_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fresh_branch_repo(tmp_path)
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    monkeypatch.setattr(push_cadence, "head_sha", lambda root: "a" * 40)
    calls = _job(monkeypatch)
    push_cadence._sweep_one(repo)
    assert calls == []


def test_sweep_still_pushes_branch_with_new_commits_and_no_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fresh_branch_repo(tmp_path, remote_ref_sha="b" * 40)
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    monkeypatch.setattr(push_cadence, "head_sha", lambda root: "a" * 40)

    calls = _job(monkeypatch)
    push_cadence._sweep_one(repo)
    assert len(calls) == 1


def test_sweep_does_not_run_on_consumer_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _fresh_branch_repo(tmp_path, remote_ref_sha="b" * 40)
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "consumer")
    calls = _job(monkeypatch)
    push_cadence._sweep_one(repo)
    assert calls == []


_LOCK_ERR = (
    "error: cannot lock ref 'refs/remotes/origin/work/x/day': Unable to create "
    "'/r/.git/refs/remotes/origin/work/x/day.lock': File exists."
)


def _ref_lock_attempt(tmp_path, monkeypatch, *, reaped):
    """One detached-job attempt (`push_background._run_one_attempt`) against a ref-lock failure."""
    from coordinator_core.warm import push_background

    repo = _repo(tmp_path)

    class _Fail:
        failed = [_LOCK_ERR]
        unconfirmed = []
        acted = []
        attempts = 1

    class _Ok:
        failed = []
        unconfirmed = []
        acted = ["push"]
        attempts = 1

    pushes = []

    def _push(root, **kw):
        pushes.append(1)
        return _Fail() if len(pushes) == 1 or not reaped else _Ok()

    reap_calls = []
    import coordinator_core.ops.push_outstanding as po
    import coordinator_core.ops.reap_stale_locks as rsl

    monkeypatch.setattr(po, "push_outstanding", _push)
    monkeypatch.setattr(
        rsl, "reap_ref_lock", lambda root, p: reap_calls.append(p) or reaped
    )
    return push_background._run_one_attempt(repo, 16.0), pushes, reap_calls


def test_ref_lock_failure_reaps_named_lock_and_retries_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, pushes, reap_calls = _ref_lock_attempt(tmp_path, monkeypatch, reaped=True)
    assert not outcome.failed
    assert len(pushes) == 2
    assert reap_calls == ["/r/.git/refs/remotes/origin/work/x/day.lock"]


def test_ref_lock_failure_left_alone_when_reaper_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, pushes, _ = _ref_lock_attempt(tmp_path, monkeypatch, reaped=False)
    assert outcome.failed
    assert len(pushes) == 1


def test_non_lock_failure_never_calls_the_reaper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import push_background

    repo = _repo(tmp_path)

    class _Fail:
        failed = ["git push: non-fast-forward"]
        unconfirmed = []
        attempts = 1

    pushes = []
    import coordinator_core.ops.push_outstanding as po
    import coordinator_core.ops.reap_stale_locks as rsl

    monkeypatch.setattr(po, "push_outstanding", lambda r, **kw: pushes.append(1) or _Fail())
    monkeypatch.setattr(rsl, "reap_ref_lock", lambda *a: pytest.fail("reaper called"))
    assert push_background._run_one_attempt(repo, 16.0).failed
    assert len(pushes) == 1


# --- the sweep's job-record mapping (read_push_job -> sweep result) ---------


def test_queued_job_logs_sweep_queued_relaunches_and_is_not_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    launches = _job(monkeypatch, "queued", last_stderr="git push: timed out", attempt=3)
    logged = []
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **kw: logged.append((a[3], a[5], kw.get("unconfirmed"))))

    assert push_cadence._sweep_one(repo) == "queued"

    assert logged == [("sweep-queued", "git push: timed out", True)]
    assert launches == [repo]


def test_running_job_with_live_pid_launches_no_second_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    launches = _job(monkeypatch, "running", pid=1, pid_start=1.0)
    monkeypatch.setattr(push_cadence, "job_pid_alive", lambda job: True)
    assert push_cadence._sweep_one(repo) == "in_flight"
    assert launches == []


def test_running_job_with_dead_pid_is_treated_as_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    launches = _job(monkeypatch, "running", pid=1, pid_start=1.0, last_stderr="timed out")
    monkeypatch.setattr(push_cadence, "job_pid_alive", lambda job: False)
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **kw: None)
    assert push_cadence._sweep_one(repo) == "queued"
    assert launches == [repo]


def test_dead_pid_running_job_writes_unconfirmed_row_never_a_push_failed_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    _job(monkeypatch, "running", pid=1, pid_start=1.0, last_stderr="timed out")
    monkeypatch.setattr(push_cadence, "job_pid_alive", lambda job: False)

    assert push_cadence._sweep_one(repo) == "queued"

    log = (repo / ".git" / "push-failures.log").read_text(encoding="utf-8")
    assert "PUSH UNCONFIRMED" in log and "sweep-queued" in log
    assert "PUSH FAILED" not in log


def test_launching_job_inside_grace_is_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    repo = _repo(tmp_path)
    launches = _job(monkeypatch, "launching", launched_at=time.time())
    assert push_cadence._sweep_one(repo) == "in_flight"
    assert launches == []


def test_pushed_record_for_an_older_sha_is_stale_and_launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    launches: list = []
    monkeypatch.setattr(push_cadence, "head_sha", lambda root: "b" * 40)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    monkeypatch.setattr(push_cadence, "no_upstream_and_no_new_commits", lambda *a: False)
    monkeypatch.setattr(
        push_cadence, "read_push_job", lambda root: {"state": "pushed", "sha": "a" * 40, "updated_at": 1.0}
    )
    monkeypatch.setattr(push_cadence, "launch_push_job", lambda root: launches.append(root) or "launching")
    assert push_cadence._sweep_one(repo) == "in_flight"
    assert launches == [repo]


def test_queued_streak_never_sends_push_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(push_cadence, "head_branch", lambda root: "work/x/day")
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **kw: None)
    _job(monkeypatch, "queued", last_stderr="timed out", attempt=3)
    alerts: list = []
    monkeypatch.setattr(push_cadence, "_alert_persistent_failure", lambda root, streak: alerts.append(streak))
    for _ in range(push_cadence.PERSISTENT_FAILURE_STREAK + 2):
        push_cadence._note_sweep_result(repo, push_cadence._sweep_one(repo))
    assert alerts == []
    assert repo not in push_cadence._backoff
