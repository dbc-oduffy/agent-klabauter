"""A row's `runtime_writes:` survives dispatch, renders as allowed, stays out of the commit pathspec and is refused under no root."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.bash_guards import _out_of_repo_allowlist as allow
from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.ops.dispatch_emit import emit, op
from coordinator_core.ops.dispatch_emit.runtime_writes import RuntimeWriteError
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow, build_waves

PLAN_REL = "docs/plans/2026-10-01-rw.md"


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    scratch = tmp_path / "scratch"
    store = tmp_path / "store"
    scratch.mkdir()
    store.mkdir()
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(scratch) if key == "paths.scratch_root" else None
    )
    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: {"stores.x.path": str(store)})
    return {"scratch": scratch, "store": store, "root": tmp_path}


def _plan(tmp_path: Path, entries: list) -> Path:
    listed = "".join(f"    - '{e}'\n" for e in entries)
    plan = (
        "---\ndeliverable_id: dlv-rw-abc123\n---\n# RW\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: row\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        f"  writes: []\n  agent_type: coordinator:executor\n  runtime_writes:\n{listed}```\n"
    )
    path = tmp_path / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan, encoding="utf-8", newline="\n")
    return path


def _entries(world) -> list:
    return [(world["scratch"] / "out" / "m.json").as_posix(), (world["store"] / "likeness").as_posix() + "/"]


def test_runtime_writes_survive_to_the_wave_row_with_writes_unchanged(world) -> None:
    entries = _entries(world)
    path = _plan(world["root"], entries)
    (row,) = read_spine(path)
    assert row.runtime_writes == tuple(entries)
    assert row.writes == []
    assert build_waves([row])[0][0].runtime_writes == tuple(entries)


def test_brief_names_each_path_as_allowed_and_the_fence_carries_them(world) -> None:
    entries = _entries(world)
    (row,) = read_spine(_plan(world["root"], entries))
    wave_row = build_waves([row])[0][0]
    block = emit._declared_scope_block(wave_row)
    assert "creates or modifies NO files" not in block
    assert "You MAY write these machine-local runtime paths" in block
    for granted in emit._runtime_write_list(wave_row):
        assert f"`{granted}`" in block
    contract = emit._row_return_contract(wave_row, PLAN_REL)
    for granted in emit._runtime_write_list(wave_row):
        assert granted in contract


def test_a_runtime_write_never_joins_the_commit_pathspec(world) -> None:
    (row,) = read_spine(_plan(world["root"], _entries(world)))
    wave_row = build_waves([row])[0][0]
    assert list(wave_row.writes) == []
    assert emit._declared_paths(wave_row) == []
    assert wave_row.writes_under == ()


def test_a_tracked_writes_row_renders_the_runtime_paths_beside_its_list(world) -> None:
    row = WaveRow(
        "C1", "t", "s", ["pkg/a.py"], [], [], runtime_writes=((world["scratch"] / "o.json").as_posix(),)
    )
    block = emit._declared_scope_block(row)
    assert "`pkg/a.py`" in block
    assert "You MAY write these machine-local runtime paths" in block


def test_a_path_under_no_configured_root_is_refused_at_emit(world, tmp_path: Path) -> None:
    elsewhere = (world["root"] / "elsewhere" / "x.json").as_posix()
    (row,) = read_spine(_plan(world["root"], [elsewhere]))
    wave_row = build_waves([row])[0][0]
    with pytest.raises(RuntimeWriteError, match="x.json"):
        emit._declared_scope_block(wave_row)


def test_a_path_under_a_configured_root_is_not_refused(world) -> None:
    row = WaveRow("C1", "t", "s", [], [], [], runtime_writes=((world["store"] / "d").as_posix() + "/",))
    assert emit._declared_scope_block(row)


def test_declared_grants_are_admitted_by_the_out_of_repo_guard(world, monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "registry"
    os_tmp = tmp_path / "os-tmp"
    registry.mkdir()
    os_tmp.mkdir()
    for var in ("TEMP", "TMP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.setenv("TMPDIR", str(os_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(os_tmp))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: None)
    path = _plan(world["root"], _entries(world))
    grants = op._plan_runtime_grants(PLAN_REL, world["root"])
    assert [g[0] for g in grants] == ["C1", "C1"]
    run_id = op._runtime_grant_run_id(PLAN_REL)
    for row_id, index, granted in grants:
        applicability.declare_run_output_root(f"{run_id}.rw.{row_id}.{index}", granted)
    session_repo = tmp_path / "session-repo"
    session_repo.mkdir()
    for _, _, granted in grants:
        target = granted + "f.json" if granted.endswith("/") else granted
        assert (
            allow.sanctioned_destination(target, session_repo=str(session_repo), session_id="s1")
            == "declared-run-output-root"
        )
    assert path.exists()


def test_plan_grants_refuse_an_unconfigured_root(world) -> None:
    _plan(world["root"], [(world["root"] / "nowhere" / "y.json").as_posix()])
    with pytest.raises(RuntimeWriteError, match="y.json"):
        op._plan_runtime_grants(PLAN_REL, world["root"])


def test_dispatch_emit_declares_each_runtime_grant_before_writing(world, monkeypatch) -> None:
    declared: list = []
    monkeypatch.setattr(
        applicability, "declare_run_output_root", lambda run_id, root: declared.append((run_id, root))
    )
    entries = _entries(world)
    plan = _plan(world["root"], entries)
    out = world["root"] / "out" / "emitted.mjs"
    out.parent.mkdir()
    op._dispatch_emit({"plan_path": str(plan), "output_path": str(out)})
    run_id = op._runtime_grant_run_id(str(plan))
    assert [d[0] for d in declared] == [f"{run_id}.rw.C1.0", f"{run_id}.rw.C1.1"]
    assert len(declared) == len(op._plan_runtime_grants(str(plan), world["root"]))
