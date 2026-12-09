"""Unpinned fire ownership: a unique authoritative record, or a typed ambiguous/unavailable outcome."""
import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage
from coordinator_core.ops.workflow_fire import fire, op
from coordinator_core.ops.workflow_fire.session_runs import fire_records_by_run, resolve_run_fire


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    return reg


def put(registry, fire_id, **extra):
    record = {"fire_id": fire_id, "state": "running", **extra}
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def snapshot(registry):
    return {p.name: p.read_bytes() for p in registry.iterdir()}


def test_two_records_without_a_binding_are_ambiguous_not_the_newest(tmp_path, registry):
    put(registry, "old", run_id="r1", started_at="2026-01-01T00:00:00+00:00")
    put(registry, "new", run_id="r1", started_at="2026-02-01T00:00:00+00:00")
    before = snapshot(registry)

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "ambiguous" and result.fire_id is None and result.record is None
    assert result.candidates == ("new", "old")
    assert snapshot(registry) == before


def test_no_record_is_unavailable(tmp_path, registry):
    put(registry, "other", run_id="r2")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.fire_id is None and result.candidates == ()


def test_unreadable_registry_is_unavailable(tmp_path, monkeypatch):
    def no_repo(*a):
        raise RuntimeError("not inside a git repository")

    monkeypatch.setattr(fire, "_registry_dir", no_repo)

    assert resolve_run_fire(tmp_path, "r1").status == "unavailable"
    assert fire_records_by_run(tmp_path) == {}


def test_one_record_is_the_unique_owner(tmp_path, registry):
    put(registry, "only", run_id="r1")
    put(registry, "other", run_id="r2")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unique" and result.fire_id == "only" and result.record["run_id"] == "r1"


def test_a_stage_binding_selects_one_of_several_records(tmp_path, registry):
    put(registry, "old", run_id="r1", started_at=time.time() + 1)
    put(registry, "new", run_id="r1", started_at=time.time() + 2)
    write_run_stage(tmp_path, "r1", "staged")
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    assert stamp_run_fire(tmp_path, "r1", "new")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unique" and result.fire_id == "new"
    assert result.basis == "stage_binding" and result.candidates == ("new", "old")


def test_a_sole_record_is_recorded_as_such_and_two_readable_plus_an_unreadable_stay_ambiguous(tmp_path, registry):
    put(registry, "only", run_id="r1")
    assert resolve_run_fire(tmp_path, "r1").basis == "sole_record"
    put(registry, "second", run_id="r1")
    (registry / "broken.json").write_text("{not json", encoding="utf-8")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "ambiguous" and result.fire_id is None and result.basis is None


def test_a_stage_binding_stays_authoritative_beside_an_unreadable_record(tmp_path, registry):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    put(registry, "bound", run_id="r1", started_at=time.time() + 1)
    put(registry, "second", run_id="r1")
    (registry / "broken.json").write_text("{not json", encoding="utf-8")
    write_run_stage(tmp_path, "r1", "staged")
    assert stamp_run_fire(tmp_path, "r1", "bound")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unique" and result.fire_id == "bound" and result.basis == "stage_binding"


def test_a_stage_binding_naming_no_record_of_the_run_does_not_resolve_ambiguity(tmp_path, registry):
    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r1")
    write_run_stage(tmp_path, "r1", "staged")
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    stamp_run_fire(tmp_path, "r1", "elsewhere")

    assert resolve_run_fire(tmp_path, "r1").status == "ambiguous"


def test_an_unreadable_record_beside_a_lone_match_leaves_ownership_unavailable(tmp_path, registry):
    put(registry, "only", run_id="r1")
    (registry / "broken.json").write_text("{not json", encoding="utf-8")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.candidates == ("only",) and result.record is None
    assert result.fire_id is None and result.status != "ambiguous"


def test_fire_status_op_returns_an_explicit_fire_id_unchanged(tmp_path, registry, monkeypatch):
    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r1")
    monkeypatch.setattr(fire, "fire_status", lambda fire_id, cwd=None: {"fire_id": fire_id, "found": True})

    assert op._workflow_fire_status({"fire_id": "b", "run_id": "r1"}, repo_root=Path(tmp_path)) == {
        "fire_id": "b", "found": True}


def test_fire_status_op_types_ambiguous_and_unavailable_run_ids(tmp_path, registry):
    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r1")

    ambiguous = op._workflow_fire_status({"run_id": "r1"}, repo_root=Path(tmp_path))
    missing = op._workflow_fire_status({"run_id": "r9"}, repo_root=Path(tmp_path))

    assert ambiguous["found"] is False and ambiguous["ownership"] == "ambiguous"
    assert ambiguous["candidates"] == ["a", "b"] and "fire_id" not in ambiguous
    assert missing["found"] is False and missing["ownership"] == "unavailable"


def test_fire_status_op_resolves_a_unique_run_id(tmp_path, registry, monkeypatch):
    put(registry, "a", run_id="r1")
    monkeypatch.setattr(fire, "fire_status", lambda fire_id, cwd=None: {"fire_id": fire_id, "found": True})

    assert op._workflow_fire_status({"run_id": "r1"}, repo_root=Path(tmp_path))["fire_id"] == "a"


def _index_owner(registry, fire_id, run_id):
    lane = registry / "owners" / "sess" / "_legacy"
    lane.mkdir(parents=True, exist_ok=True)
    (lane / fire_id).write_text(json.dumps({"run_id": run_id}), encoding="utf-8")


def test_an_unreadable_record_the_index_gives_to_another_run_does_not_block_a_lone_owner(tmp_path, registry):
    put(registry, "only", run_id="r1")
    (registry / "broken.json").write_text("{not json", encoding="utf-8")
    _index_owner(registry, "broken", "r2")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unique" and result.fire_id == "only"
    assert resolve_run_fire(tmp_path, "r2").status == "unavailable"


def test_a_record_that_fails_to_open_beside_a_lone_match_is_unavailable_never_ambiguous(tmp_path, registry, monkeypatch):
    put(registry, "only", run_id="r1")
    put(registry, "blocked", run_id="r1")
    real = fire._read_record

    def flaky(path):
        return None if path.stem == "blocked" else real(path)

    monkeypatch.setattr(fire, "_read_record", flaky)

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.fire_id is None and result.record is None
    assert fire_records_by_run(tmp_path)["r1"].status == "unavailable"


def test_a_matching_owner_hint_never_selects_when_two_readable_records_match(tmp_path, registry):
    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r1")
    _index_owner(registry, "a", "r1")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "ambiguous" and result.fire_id is None and result.basis is None
    assert result.candidates == ("a", "b")


def test_a_hint_naming_a_different_run_never_binds_for_this_run(tmp_path, registry):
    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r2")
    _index_owner(registry, "b", "r1")
    _index_owner(registry, "a", "r2")

    one = resolve_run_fire(tmp_path, "r1")
    two = resolve_run_fire(tmp_path, "r2")

    assert one.status == "unique" and one.fire_id == "a" and one.basis == "sole_record"
    assert two.status == "unique" and two.fire_id == "b"


def test_a_hint_naming_a_different_run_never_resolves_a_run_with_no_record(tmp_path, registry):
    put(registry, "a", run_id="r2")
    _index_owner(registry, "a", "r1")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.fire_id is None and result.candidates == ()


def test_a_stage_binding_beside_a_second_readable_match_is_authoritative_and_recorded(tmp_path, registry):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    put(registry, "a", run_id="r1", started_at=time.time() + 1)
    put(registry, "b", run_id="r1", started_at=time.time() + 2)
    _index_owner(registry, "a", "r1")
    write_run_stage(tmp_path, "r1", "staged")
    assert stamp_run_fire(tmp_path, "r1", "a")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unique" and result.fire_id == "a" and result.basis == "stage_binding"
    assert result.candidates == ("a", "b")


def test_an_oversized_or_changed_same_run_record_beside_a_readable_one_is_unavailable_not_ambiguous(
        tmp_path, registry, monkeypatch):
    put(registry, "readable", run_id="r1")
    put(registry, "changed", run_id="r1")
    real = fire._read_record
    monkeypatch.setattr(fire, "_read_record", lambda path: None if path.stem == "changed" else real(path))
    _index_owner(registry, "changed", "r1")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.fire_id is None and result.record is None


def test_an_unreadable_record_the_index_gives_to_this_run_still_leaves_it_unavailable(tmp_path, registry):
    put(registry, "only", run_id="r1")
    (registry / "broken.json").write_text("{not json", encoding="utf-8")
    _index_owner(registry, "broken", "r1")

    assert resolve_run_fire(tmp_path, "r1").status == "unavailable"


def test_a_stale_stage_pointer_to_an_older_generation_fire_does_not_bind_as_current(tmp_path, registry):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    put(registry, "older", run_id="r1", started_at=time.time() - 3600)
    put(registry, "current", run_id="r1", started_at=time.time() + 1)
    write_run_stage(tmp_path, "r1", "staged")
    assert stamp_run_fire(tmp_path, "r1", "older")

    result = resolve_run_fire(tmp_path, "r1")

    assert result.status == "unavailable" and result.fire_id is None and result.record is None
    assert result.candidates == ("current", "older") and "predates" in result.reason


def test_a_stage_pointer_to_a_fire_with_no_birth_time_is_unproven(tmp_path, registry):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_fire

    put(registry, "a", run_id="r1")
    put(registry, "b", run_id="r1", started_at=time.time() + 1)
    write_run_stage(tmp_path, "r1", "staged")
    assert stamp_run_fire(tmp_path, "r1", "a")

    assert resolve_run_fire(tmp_path, "r1").status == "unavailable"


def test_a_rearmed_run_wall_drops_the_previous_generations_stage_pointer(tmp_path, registry):
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, stamp_run_fire

    put(registry, "a", run_id="r1", started_at=time.time() + 1)
    put(registry, "b", run_id="r1", started_at=time.time() + 2)
    write_run_stage(tmp_path, "r1", "staged")
    assert stamp_run_fire(tmp_path, "r1", "a")
    write_run_stage(tmp_path, "r1", "halted")
    write_run_stage(tmp_path, "r1", "staged")

    assert "fire_id" not in read_run_stage(tmp_path, "r1")
    assert resolve_run_fire(tmp_path, "r1").status == "ambiguous"
