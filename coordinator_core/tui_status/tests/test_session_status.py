"""The current native owner reads one complete status publication."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import psutil
import pytest

from coordinator_core import atomic_replace
from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.workflow_fire import fire_owner_index
from coordinator_core.tui_status import session_status as status


@pytest.fixture
def owners(tmp_path):
    first = status.SessionOwner(str(uuid4()), "first-generation", "muse-mine")
    other = status.SessionOwner(str(uuid4()), "other-generation", "muse-other")
    current = {owner.session_id: owner for owner in (first, other)}
    return first, other, current, status.SessionStatusStore(tmp_path, resolve_owner=current.get)


def test_exact_owner_across_restart_and_terminal_run(owners):
    first, other, current, store = owners
    landed = status.SessionRun("run-a", "landed", "landed")
    halted = status.SessionRun("run-b", "halted", "halted")
    store.publish(first, run=landed)
    store.publish(other, run=halted)
    assert store.read(first.session_id).run == landed
    assert store.read(other.session_id).run == halted
    assert store.read(str(uuid4())) is None

    restarted = status.SessionOwner(first.session_id, "next-generation", "muse-new")
    current[first.session_id] = restarted
    assert store.read(first.session_id) is None
    store.publish(restarted)
    store.publish(first, run=landed)
    assert store.read(first.session_id).owner == restarted
    assert store.read(first.session_id).run is None
    assert store.read(other.session_id).run == halted
    del current[first.session_id]
    assert store.read(first.session_id) is None


def test_whole_replacement_and_single_version(owners, tmp_path, monkeypatch):
    first, _, current, store = owners
    reader = status.SessionStatusStore(tmp_path, resolve_owner=current.get)
    rates = status.EffectiveRates("effective config", 1.5, 3.0, 0.2)
    usage = (status.ModelUsage("provider", "model", 0, None, 2, rates),)
    old = store.publish(first, run=status.SessionRun("run-a", "staged"), usage=usage)
    ready, resume = Event(), Event()
    replace = atomic_replace._replace_with_retry

    def pause(source, destination):
        ready.set()
        assert resume.wait(5)
        replace(source, destination)

    monkeypatch.setattr(atomic_replace, "_replace_with_retry", pause)
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(store.publish, first)
        try:
            assert ready.wait(5)
            observed = reader.read(first.session_id)
            assert observed.version == old.version
            assert observed.run.stage == "staged"
        finally:
            resume.set()
        new = future.result(timeout=5)

    assert reader.read(first.session_id) == new
    assert new.run is None and new.usage is None
    assert new.version != observed.version
    assert observed.usage == usage
    assert observed.usage[0].input_tokens == 0 and observed.usage[0].output_tokens is None


def test_default_reader_tracks_keyed_registration_end_and_restart(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "settings_home", lambda: tmp_path)
    sid = str(uuid4())
    host = psutil.Process()
    directory = host_session_registry.registry_dir(provider="mistral")
    directory.mkdir(parents=True)
    path = directory / f"{sid}.json"
    row = {"session_id": sid, "provider": "mistral", "schema_version": 1, "cwd": str(tmp_path),
           "pid": host.pid, "start_epoch": host.create_time(), "observed_at": host.create_time(),
           "address_version": 1, "name": "vibe-exact"}
    path.write_text(json.dumps(row), encoding="utf-8")

    store = status.SessionStatusStore(tmp_path / "snapshots")
    owner = status.registered_session_owner(sid)
    terminal = store.publish(owner, run=status.SessionRun("run-a", "landed", "landed"))
    assert store.read(sid) == terminal

    row["start_epoch"] -= 60
    path.write_text(json.dumps(row), encoding="utf-8")
    assert store.read(sid) is None
    row["start_epoch"] = host.create_time()
    host_session_registry.unregister(sid)
    assert store.read(sid) is None
    row.update(observed_at=row["observed_at"] + 1, name="vibe-restarted")
    path.write_text(json.dumps(row), encoding="utf-8")
    restarted = status.registered_session_owner(sid)
    assert restarted.generation != owner.generation
    assert restarted.alias == "vibe-restarted"
    assert store.read(sid) is None
    idle = store.publish(restarted)
    assert store.read(sid) == idle


def test_missing_alias_is_unknown_and_uuid_is_exact(tmp_path, monkeypatch):
    from coordinator_core.session import host_session_registry

    sid = str(uuid4())
    row = {"session_id": sid, "pid": 1, "start_epoch": 2, "observed_at": 3.5, "name": "fallback"}
    monkeypatch.setattr(host_session_registry, "lookup", lambda key: row if key == sid else None)
    store = status.SessionStatusStore(tmp_path)
    first = status.registered_session_owner(sid)
    assert first.alias is None
    row.update(address_version=1, name="exact-alias")
    same_generation = status.registered_session_owner(sid)
    assert same_generation.generation == first.generation
    store.publish(same_generation, usage=())
    assert store.read(sid).owner.alias == "exact-alias"
    assert store.read(sid).usage == ()
    assert store.read(sid.upper()) is None
    assert store.read("../escape") is None
    row["observed_at"] += 1
    assert store.read(sid) is None


def test_binding_published_during_read_does_not_mix_run_and_usage(owners, tmp_path, monkeypatch):
    first, _, current, store = owners
    reader = status.SessionStatusStore(tmp_path, resolve_owner=current.get)
    usage = (status.ModelUsage("provider", "model", input_tokens=7),)
    old = store.publish(first, usage=usage)
    monkeypatch.setattr(status, "registered_session_owner", lambda session_id: None)
    ask_contract.write_run_stage_at(
        ask_contract.record_dir(tmp_path, "run-new"), "minted", session_id=first.session_id
    )
    decode_usage = status.ModelUsage

    def decode_and_bind(**fields):
        store.bind_run(first, tmp_path, "run-new")
        return decode_usage(**fields)

    with monkeypatch.context() as patch:
        patch.setattr(status, "ModelUsage", decode_and_bind)
        observed = reader.read(first.session_id)

    assert observed == old
    new = reader.read(first.session_id)
    assert new.run == status.SessionRun("run-new", "minted")
    assert new.usage == usage and new.version != old.version
    cleared = store.publish(first)
    assert reader.read(first.session_id) == cleared


def test_replaced_binding_is_discarded_during_live_stage_read(owners, tmp_path, monkeypatch):
    first, _, _, store = owners
    store.bind_run(first, tmp_path, "run-old")
    replacement = []

    def replace_binding(repo_root, session_id, run_id, *, include_phase, generation, allow_unfired):
        assert (repo_root, session_id, run_id, include_phase, generation, allow_unfired) == (
            tmp_path, first.session_id, "run-old", True, first.generation, True)
        replacement.append(store.publish(first))
        return status.SessionRun(run_id, "landed", "landed")

    monkeypatch.setattr(status, "session_run_status", replace_binding)
    observed = store.read(first.session_id)
    assert replacement == [observed]
    assert observed.run is None


@pytest.mark.parametrize("terminal", ["landed", "halted"])
def test_binding_tracks_stage_and_outcome_for_its_registration(owners, tmp_path, terminal):
    first, other, current, store = owners
    ask_contract.stamp_run_stage(tmp_path, "run-a", "minted", session_id=first.session_id)
    ask_contract.stamp_run_stage(tmp_path, "run-b", "minted", session_id=other.session_id)
    store.bind_run(first, tmp_path, "run-a")
    store.bind_run(other, tmp_path, "run-b")
    minted = store.read(first.session_id)
    assert minted.run == status.SessionRun("run-a", "minted")
    ask_contract.write_run_stage(tmp_path, "run-a", "staged")
    assert ask_contract.stamp_run_phase_at(ask_contract.record_dir(tmp_path, "run-a"), "review")
    review = store.read(first.session_id)
    assert review.run == status.SessionRun("run-a", "review")
    assert review.version != minted.version
    ask_contract.write_run_stage(tmp_path, "run-a", terminal)
    assert store.read(first.session_id).run == status.SessionRun("run-a", terminal, terminal)
    assert store.read(other.session_id).run == status.SessionRun("run-b", "minted")

    current[first.session_id] = status.SessionOwner(first.session_id, "restarted")
    assert store.read(first.session_id) is None
    assert store.read(other.session_id).run == status.SessionRun("run-b", "minted")


@pytest.fixture
def fires(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire

    registry = tmp_path / "fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    return registry


def put_fire(registry, owner, fire_id, run_id, **extra):
    record = {"fire_id": fire_id, "executor": "headless", "state": "running", "run_id": run_id,
              "caller_session_id": owner.session_id, "registration_generation": owner.generation, **extra}
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")
    fire_owner_index.record_owner_entry(registry, record)


def put_phase(registry, fire_id, label):
    journal = registry / "headless" / fire_id / "journal.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"type": "agent", "label": label}) + "\n", encoding="utf-8")


def stamp_fire(tmp_path, run_id, stage, owner, fire_id):
    path = ask_contract.write_run_stage_at(ask_contract.record_dir(tmp_path, run_id), stage, session_id=owner.session_id)
    row = json.loads(path.read_text())
    row.update(fire_id=fire_id, registration_generation=owner.generation)
    path.write_text(json.dumps(row))


def test_empty_store_recovery_follows_two_active_fires_and_the_newer_ones_end(tmp_path, fires):
    owner = status.SessionOwner(str(uuid4()), "gen-1", "muse-mine", tmp_path)
    reader = status.SessionStatusStore(tmp_path / "snapshots", resolve_owner=lambda sid: owner)
    stranger = status.SessionOwner(str(uuid4()), "gen-1")
    put_fire(fires, owner, "f-old", "run-old", started_at=1)
    put_fire(fires, owner, "f-new", "run-new", started_at=2)
    put_fire(fires, status.SessionOwner(owner.session_id, "retired"), "f-stale", "run-stale", started_at=9)
    put_fire(fires, stranger, "f-other", "run-other", started_at=8)

    both = reader.read(owner.session_id)
    assert both.run == status.SessionRun("run-new", "running", fire_id="f-new")
    put_fire(fires, owner, "f-new", "run-new", started_at=2, state="exited", outcome="clean", exit_code=0)
    older = reader.read(owner.session_id)
    assert older.run == status.SessionRun("run-old", "running", fire_id="f-old")
    put_fire(fires, owner, "f-old", "run-old", started_at=1, state="exited", outcome="failed", exit_code=1)
    finished = reader.read(owner.session_id)
    assert finished.run == status.SessionRun("run-new", "exited", "clean", "f-new", 0)
    assert len({both.version, older.version, finished.version}) == 3

    restarted = status.SessionOwner(owner.session_id, "gen-2", "muse-mine", tmp_path)
    reader = status.SessionStatusStore(tmp_path / "snapshots", resolve_owner=lambda sid: restarted)
    assert reader.read(owner.session_id) is None


def test_recovered_fire_supersedes_the_halted_terminal_of_its_predecessor(tmp_path, fires):
    owner = status.SessionOwner(str(uuid4()), "gen-1", "muse-mine", tmp_path)
    store = status.SessionStatusStore(tmp_path / "snapshots", resolve_owner=lambda sid: owner)
    stamp_fire(tmp_path, "run-a", "halted", owner, "fire-1")
    put_fire(fires, owner, "fire-1", "run-a", started_at=1, state="exited", outcome="failed", exit_code=1)
    put_fire(fires, owner, "fire-2", "run-a", started_at=2)
    put_phase(fires, "fire-2", "review:coordinator:op-relay")
    review = status.SessionRun("run-a", "review", fire_id="fire-2")

    assert store.read(owner.session_id).run == review
    store.bind_run(owner, tmp_path, "run-a")
    assert store.read(owner.session_id).run == review

    put_fire(fires, owner, "fire-2", "run-a", started_at=2, state="exited", outcome="clean", exit_code=0)
    stamp_fire(tmp_path, "run-a", "halted", owner, "fire-2")
    assert store.read(owner.session_id).run == status.SessionRun("run-a", "halted", "halted", "fire-2", 0)


def test_bind_run_keeps_usage_of_its_own_registration_only(owners, tmp_path):
    first, _, current, store = owners
    rates = status.EffectiveRates("effective config", 1.5, 3.0)
    usage = (status.ModelUsage("provider", "model-a", 1, 2, 3, rates, 4), status.ModelUsage("provider", "model-b", 5))
    store.publish(first, usage=usage)
    stamp_fire(tmp_path, "run-a", "minted", first, "fire-1")
    store.bind_run(first, tmp_path, "run-a")
    bound = store.read(first.session_id)
    assert bound.usage == usage and bound.run == status.SessionRun("run-a", "minted")

    restarted = status.SessionOwner(first.session_id, "next-generation", "muse-new")
    current[first.session_id] = restarted
    store.bind_run(restarted, tmp_path, "run-a")
    assert store.read(first.session_id).usage is None
    current[first.session_id] = first
    assert store.read(first.session_id).usage == usage


def test_bound_live_fire_reads_one_receipt_when_stage_has_no_fire_stamp(tmp_path, fires, monkeypatch):
    owner = status.SessionOwner(str(uuid4()), "gen-1", repo_root=tmp_path)
    store = status.SessionStatusStore(tmp_path / "snapshots", resolve_owner=lambda sid: owner)
    store.bind_run(owner, tmp_path, "run-a", fire_id="fire-2")
    put_fire(fires, owner, "fire-2", "run-a", started_at=2)
    put_phase(fires, "fire-2", "review:coordinator:op-relay")

    def fail_scan(*args):
        pytest.fail("the registered active fire must not enumerate fire history")

    monkeypatch.setattr(type(fires), "glob", fail_scan)
    assert store.read(owner.session_id).run == status.SessionRun(
        "run-a", "review", fire_id="fire-2",
        next_action="""coordinator-invoke workflow.fire_wait '{"fire_id":"fire-2"}'""", freshness="live",
    )
