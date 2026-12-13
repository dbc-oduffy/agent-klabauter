"""A row's `runtime_writes:` survives dispatch, renders as allowed, stays out of the commit pathspec and is refused under no root."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _out_of_repo_allowlist as allow
from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import emit, op
from coordinator_core.ops.dispatch_emit.commit_request import parse_marker
from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path
from coordinator_core.ops.dispatch_emit.runtime_writes import RuntimeWriteError
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow, build_waves

PLAN_REL = "docs/plans/2026-10-01-rw.md"


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    root = tmp_path / "synthetic"
    scratch = tmp_path / "scratch"
    store = tmp_path / "store"
    registry = tmp_path / "registry"
    foreign = tmp_path / "foreign"
    for directory in (root, scratch, store, registry, foreign):
        directory.mkdir()
    (root / ".git").mkdir()
    (registry / "registry.toml").write_text(
        f"[paths]\nscratch_root = {json.dumps(str(scratch))}\n[stores.x]\npath = {json.dumps(str(store))}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.chdir(foreign)
    return {"scratch": scratch, "store": store, "root": root}


def _plan(tmp_path: Path, entries: list, *extra_rows: str, writes: tuple = ()) -> Path:
    plan = (
        "---\ndeliverable_id: dlv-rw-abc123\n---\n# RW\n\n## Tasks\n\n```yaml plan-tasks\n"
        + _row("C1", entries, writes)
        + "".join(extra_rows)
        + "```\n"
    )
    path = tmp_path / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan, encoding="utf-8", newline="\n")
    return path


def _row(row_id: str, entries: list, writes: tuple = ()) -> str:
    return (
        f"- id: {row_id}\n  title: row {row_id}\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        f"  writes: {json.dumps(writes)}\n  agent_type: coordinator:executor\n"
        f"  runtime_writes: {json.dumps(entries)}\n"
    )


def _emit_plan(world, plan: Path, **params) -> Path:
    out = world["root"] / "emitted.mjs"
    op._dispatch_emit({"plan_path": str(plan), "output_path": str(out), **params})
    return out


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


@pytest.fixture
def isolated_authority(monkeypatch, tmp_path: Path) -> Path:
    os_tmp = tmp_path / "os-tmp"
    os_tmp.mkdir()
    for var in ("TEMP", "TMP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TMPDIR", str(os_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(os_tmp))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: None)
    session_repo = tmp_path / "session-repo"
    session_repo.mkdir()
    return session_repo


def test_declared_grants_are_admitted_by_the_out_of_repo_guard(world, isolated_authority) -> None:
    entries = _entries(world)
    _emit_plan(world, _plan(world["root"], entries))
    for granted in entries:
        target = granted + "f.json" if granted.endswith("/") else granted
        assert (
            allow.sanctioned_destination(target, session_repo=str(isolated_authority), session_id="s1")
            == "declared-run-output-root"
        )


def test_plan_grants_refuse_an_unconfigured_root(world, isolated_authority) -> None:
    plan = _plan(world["root"], [*_entries(world), (world["root"] / "nowhere" / "y.json").as_posix()])
    with pytest.raises(RuntimeWriteError, match="y.json"):
        _emit_plan(world, plan)
    out = world["root"] / "emitted.mjs"
    assert not out.exists()
    assert not emission_receipt_path(out).exists()
    assert not list(applicability.run_output_roots_dir().glob("*.json"))


def test_dispatch_emit_declares_each_runtime_grant_before_writing(world, monkeypatch) -> None:
    declared: list = []
    monkeypatch.setattr(
        applicability, "declare_run_output_root", lambda run_id, root: declared.append((run_id, root))
    )
    entries = _entries(world)
    plan = _plan(world["root"], entries)
    _emit_plan(world, plan)
    run_id = op._runtime_grant_run_id(str(plan))
    assert declared == [(f"{run_id}.rw.C1.{index}", path) for index, path in enumerate(entries)]


@pytest.mark.parametrize("mode", ["held", "landed", "review"])
@pytest.mark.parametrize("configured", [True, False], ids=["configured", "outside-root"])
def test_dispatch_emit_excludes_grants_from_rows_without_workers(
    world, isolated_authority, monkeypatch, mode, configured
) -> None:
    active = _entries(world)
    excluded = ((world["scratch"] if configured else world["root"]) / "excluded.json").as_posix()
    plan = _plan(world["root"], active, _row("C2", [excluded]))
    if mode == "review":
        # The synthetic repo has no history. Pin the review boundary only.
        monkeypatch.setattr(emit, "_pin_review_terminal", lambda *_: "a" * 40)
        params = {"review_only_rows": ["C2"], "run_base_sha": "a" * 40}
    elif mode == "held":
        params = {"hold_rows": ["C2"], "hold_reason": "synthetic hold"}
    else:
        params = {"landed_rows": ["C2"]}
    script = _emit_plan(world, plan, **params).read_text(encoding="utf-8")
    assert excluded not in script
    assert _registered_paths() == (set() if mode == "review" else set(active))


def _registered_paths() -> set[str]:
    return {
        json.loads(path.read_text(encoding="utf-8"))["root"]
        for path in applicability.run_output_roots_dir().glob("*.json")
    }


def test_dispatch_emit_preserves_both_grants_in_a_merged_worker(world, isolated_authority, monkeypatch) -> None:
    initialized = run_git(["init", "--quiet"], cwd=str(world["root"]))
    assert initialized.returncode == 0, initialized.stderr
    first, second = _entries(world)
    plan = _plan(
        world["root"], [first], _row("C2", [second], ("pkg/b.py",)), writes=("pkg/a.py",)
    )
    row_manifest = {}
    shape_rows_for_emit = emit.shape_rows_for_emit

    def record_shaped_rows(rows, raw_by_id):
        shaped, raw, merges = shape_rows_for_emit(rows, raw_by_id)
        row_manifest.update(raw)
        return shaped, raw, merges

    monkeypatch.setattr(emit, "shape_rows_for_emit", record_shaped_rows)
    out = _emit_plan(world, plan)
    script = out.read_text(encoding="utf-8")
    request = parse_marker(script)
    assert request is not None
    (chunk,) = request.chunks
    assert chunk.id == "C1-C2"
    assert row_manifest[chunk.id]["runtime_writes"] == [first, second]
    assert set(chunk.gating_paths()) == {"pkg/a.py", "pkg/b.py"}
    assert {first, second}.isdisjoint(chunk.paths)
    receipt = json.loads(emission_receipt_path(out).read_text(encoding="utf-8"))
    landing = "\n".join(receipt["landing_markers"])
    assert chunk.id in landing
    assert first not in landing and second not in landing
    assert "You MAY write these machine-local runtime paths" in script
    assert first in script and second in script
    assert _registered_paths() == {first, second}
    for target in (first, second + "child.json"):
        assert (
            allow.sanctioned_destination(target, session_repo=str(isolated_authority), session_id="s1")
            == "declared-run-output-root"
        )
    for target in (first + ".bak", second.rstrip("/") + "-sibling/child.json"):
        assert allow.sanctioned_destination(target, session_repo=str(isolated_authority), session_id="s1") is None
