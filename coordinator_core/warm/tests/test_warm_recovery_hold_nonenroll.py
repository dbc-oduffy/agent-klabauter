"""The warm engine skips a held checkout in every autonomous recovery path and never enrolls a scratch or build root."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.warm import breadcrumb, idle, lifecycle, recovery_roots, server

HOLD = (".coordinator-local", "automatic-recovery.hold")


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


def _checkout(path: Path) -> Path:
    return write_checkout_head(path)


def _hold(repo: Path) -> Path:
    marker = Path(repo, *HOLD)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("held\n", encoding="utf-8")
    return marker


@pytest.fixture
def repos(tmp_path):
    return _checkout(tmp_path / "held"), _checkout(tmp_path / "sibling")


@pytest.fixture
def ctx(tmp_path, repos, monkeypatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset(repos))
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", raising=False)
    context = server._ServerContext(
        name="pipe-hold", sid="sid-hold", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    monkeypatch.setattr(context, "served_repos", lambda: list(repos))
    yield context
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def _stub_passes(monkeypatch, ctx, seen):
    import importlib

    from coordinator_core.ops.dispatch_emit import pending_oracle, staged_stall, stranded_wait
    from coordinator_core.ops.workflow_fire import completion

    catchup = importlib.import_module("coordinator_core.cartography.atlas_catchup")

    def record(label):
        return lambda roots, *_, **__: seen.update({label: list(roots)}) or False

    monkeypatch.setattr(server._push_cadence(), "registry_sweep_repos", list)
    monkeypatch.setattr(ctx._drain_trigger, "maintain_fire_owners", record("owners"))
    monkeypatch.setattr(catchup, "on_idle_tick", record("atlas"))
    monkeypatch.setattr(staged_stall, "on_idle_tick", record("stalls"))
    monkeypatch.setattr(stranded_wait, "on_idle_tick", record("stranded"))
    monkeypatch.setattr(pending_oracle, "on_idle_tick", record("pending"))
    monkeypatch.setattr(drain, "held_tick", record("held"))
    monkeypatch.setattr(completion, "on_idle_tick", record("completion"))
    maintenance_tick = importlib.import_module("coordinator_core.git.maintenance_tick")
    monkeypatch.setattr(maintenance_tick, "on_idle_tick", record("maintenance"))
    monkeypatch.setattr(
        server._push_cadence(),
        "on_idle_tick",
        lambda *, served_repos, **_: seen.update({"push": list(served_repos())}),
    )


def test_one_idle_tick_hands_only_the_sibling_to_every_idle_pass(ctx, repos, monkeypatch):
    held, sibling = repos
    _hold(held)
    seen: dict = {}
    _stub_passes(monkeypatch, ctx, seen)
    ctx._idle_tick()
    for label in ("owners", "atlas", "stalls", "stranded", "held", "pending", "completion", "maintenance", "push"):
        assert seen[label] == [sibling], label


def test_removing_the_marker_restores_every_recovery_pass(ctx, repos, monkeypatch):
    held, sibling = repos
    marker = _hold(held)
    seen: dict = {}
    _stub_passes(monkeypatch, ctx, seen)
    ctx._idle_tick()
    assert seen["atlas"] == [sibling]
    marker.unlink()
    ctx._idle_tick()
    for label in ("owners", "atlas", "stalls", "stranded", "held", "pending", "completion", "maintenance", "push"):
        assert seen[label] == [held, sibling], label


def test_a_held_repo_starts_no_ask_spool_drain_for_any_caller(repos, monkeypatch):
    held, sibling = repos
    _hold(held)
    started: list = []
    monkeypatch.setattr(drain, "run", lambda root, *a, **k: started.append(root))
    monkeypatch.setattr(server, "_prepare_fire_owners", lambda root: None)
    server._run_ask_spool_drain(held)
    assert started == []
    server._run_ask_spool_drain(sibling)
    assert started == [str(sibling)]

    spawned: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: spawned.append(root))
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    monkeypatch.setattr(recovery_roots, "idle_eligible", lambda root: True)
    trigger = server._DrainTrigger()
    trigger.maybe_drain(held)
    trigger.maybe_drain(held, force=True)
    trigger.maybe_drain(held, spooled_after_last_drain=True)
    assert spawned == []
    trigger.maybe_drain(sibling, force=True)
    assert spawned == [sibling]


def test_a_recorded_held_land_resume_root_resolves_to_no_repo(ctx, repos):
    held, sibling = repos
    marker = _hold(held)
    assert ctx._land_resume_repo({"repo_root": str(held)}) is None
    assert ctx._land_resume_repo({"repo_root": str(sibling)}) == sibling
    marker.unlink()
    assert ctx._land_resume_repo({"repo_root": str(held)}) == held


def test_a_claimed_land_resume_whose_root_became_held_is_requeued_never_finished(ctx, repos, monkeypatch, tmp_path):
    import time

    from coordinator_core.ops.dispatch_emit import land_resume

    held, _ = repos
    params = {"root": str(held), "mode": "product"}
    assert land_resume.enqueue(None, "run-held", params, "leg")
    claimed = land_resume.next_due(None, time.time())
    assert claimed is not None
    _hold(held)
    monkeypatch.setattr(ctx, "_pool_dispatch", lambda request: pytest.fail("a held root is never dispatched"))
    ctx._land_resume_attempt(land_resume, land_resume.read_entry(claimed))
    queue = land_resume.queue_dir(None)
    assert (queue / "run-held.json").exists()
    assert not (queue / "run-held.done").exists() and not (queue / "run-held.claimed").exists()


def test_the_run_id_fallback_skips_a_held_or_non_checkout_served_repo(ctx, repos, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_leg_record
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    held, sibling = repos
    gone = tmp_path / "gone"
    for repo in (held, sibling):
        record = record_dir(repo, "run-x") / land_leg_record.FILE_NAME
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("{}", encoding="utf-8")
    _hold(held)
    monkeypatch.setattr(ctx, "served_repos", lambda: [gone, held, sibling])
    assert ctx._land_resume_repo({"run_id": "run-x", "repo_root": ""}) == sibling
    assert ctx._land_resume_repo({"run_id": "run-x", "repo_root": "relative/root"}) is None
    assert not gone.exists()


def test_a_scratch_or_build_root_checkout_is_refused_enrollment(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    build = tmp_path / "build"
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(scratch))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(build))
    real = server._ServerContext(
        name="pipe-enroll", sid="sid-enroll", version_state=_FakeVersionState(), engine_root=tmp_path
    )
    drains: list = []
    monkeypatch.setattr(real._drain_trigger, "maybe_drain", lambda root, **kw: drains.append(root))
    monkeypatch.setattr(server._ServerContext, "_sweep_dead_owner_ref_locks", staticmethod(lambda root: None))
    inside = _checkout(scratch / "x")
    built = _checkout(build / "y")
    ordinary = _checkout(tmp_path / "project")
    real.record_served_repo(inside)
    real.record_served_repo(built)
    assert real.served_repos() == [] and drains == []
    real.record_served_repo(ordinary)
    assert real.served_repos() == [ordinary] and drains == [ordinary]


def test_a_real_unheld_checkout_still_reaches_every_pass_beside_a_held_and_a_missing_root(
    ctx, repos, tmp_path, monkeypatch
):
    held, sibling = repos
    _hold(held)
    gone = tmp_path / "gone"
    stub = tmp_path / "stub"
    stub.mkdir()
    monkeypatch.setattr(ctx, "served_repos", lambda: [held, sibling, gone, stub])
    seen: dict = {}
    _stub_passes(monkeypatch, ctx, seen)
    ctx._idle_tick()
    for label in ("owners", "atlas", "stalls", "stranded", "held", "pending", "completion", "maintenance", "push"):
        assert seen[label] == [sibling], label
    assert not gone.exists()


def test_the_warm_drain_of_a_transiently_missing_root_keeps_the_queued_ask_and_creates_no_directory(
    tmp_path, monkeypatch
):
    from coordinator_core.ask_spool import record

    root = _checkout(tmp_path / "repo")
    payload = b'{"tool_name":"Workflow","tool_input":{"name":"x","args":{}}}'
    sid, _ = record.spool_ask(str(root), payload, session_id="s", tool_use_id="t", reason="r")
    moved = tmp_path / "unmounted"
    root.rename(moved)
    monkeypatch.setattr(server, "_prepare_fire_owners", lambda root: None)
    server._run_ask_spool_drain(root)
    assert not root.exists()
    moved.rename(root)
    assert Path(record.entry_path(str(root), sid)).exists()
    assert not Path(record.entry_path(str(root), sid, record.WITHDRAWN_SUFFIX)).exists()
