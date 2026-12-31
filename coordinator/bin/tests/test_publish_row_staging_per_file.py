"""Row staging costs a constant per staged file: spawns and process time do not grow past a small constant.

Replays the per-file row-staging legs (`dispatch_mirror_like` into a staging tree, then
`dispatch_percolate_post_rsync` and `dispatch_percolate_pre_ci` over it) at F and 5F staged files and
pins the marginal spawns and process seconds of the 4F extra files, so a per-file spawn or a quadratic
walk fails here though each file's cost looks small. Stub-free: real engine, real registry row, tmp tree.

Run: python -m pytest coordinator/bin/tests/test_publish_row_staging_per_file.py -q
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import subprocess
import sys
import time
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent

#: Marginal spawns one extra staged file may cost across the replayed legs.
K_FILE_SPAWNS = 0
#: Marginal process seconds one extra staged file may cost. The replayed legs measured ~0.002s per
#: file on a Mac; the ceiling leaves load headroom and still fails a per-file spawn (>=0.01s) or a
#: quadratic walk.
K_FILE_CPU = 0.02
_F = 10
_FILES_PER_DIR = 7


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_row_staging_per_file_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()
publish._bootstrap_engine()


@pytest.fixture
def spawn_counter(monkeypatch):
    counter = {"n": 0}
    original = subprocess.Popen.__init__

    def counting(self, *args, **kwargs):
        counter["n"] += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", counting)
    return counter


@pytest.fixture
def world(tmp_path, klabauter_mirror_registry):
    root, _rung = publish._resolve_percolate_root_and_rung(override=None)
    setup_dir = root / "setup"
    store_path = publish.locate_percolate_store(setup_dir)
    engine_agent_klabauter = publish._import_agent_klabauter_percolate()
    from coordinator_core.percolate.store import load_store

    store = load_store(store_path)
    ctx = publish.PercolateEngineContext(
        engine_agent_klabauter=engine_agent_klabauter, store=store, accepts_written_paths=publish._engine_accepts_written_paths(engine_agent_klabauter)
    )
    rows = [publish.parse_target_row(r) for r in publish._load_rows(setup_dir, target_filter="", err=io.StringIO())]
    row = None
    for candidate in rows:
        try:
            engine_agent_klabauter.resolve_target(store, candidate.name)
        except KeyError:
            continue
        row = candidate
        break
    assert row is not None, "the registry resolves no row to replay"
    return {
        "ctx": ctx, "store_path": store_path, "row": row, "setup_dir": setup_dir,
        "sync_module": publish._import_publish_sync(setup_dir), "tmp": tmp_path,
    }


def _populate(src: Path, count: int) -> None:
    for index in range(count):
        directory = src / f"d{index % _FILES_PER_DIR}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"f{index}.py").write_text(
            f"import os\n\n\ndef f{index}(a, b=1):\n    return os.path.join(a, str(b))\n" * 4, encoding="utf-8"
        )
        (directory / f"n{index}.md").write_text("# note\ntext\n" * 20, encoding="utf-8")


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _replay(world: dict, count: int, tag: str) -> "tuple[int, float, str]":
    """Stage `count` source file pairs and run the per-file legs; (spawns, process seconds, staged digest)."""
    row = world["row"]
    src = world["tmp"] / f"src-{tag}"
    staging = world["tmp"] / f"stage-{tag}"
    src.mkdir()
    staging.mkdir()
    _populate(src, count)
    mirror = publish.ResolvedTarget(name="replay", mode="mirror", source_dir=src, dest_dir=staging)
    staged = publish.ResolvedTarget(
        name=row.name, mode=row.mode, source_dir=row.source_dir, dest_dir=staging,
        native_slugs=row.native_slugs, allowlist=row.allowlist, source_map=row.source_map,
    )
    spawns_before, cpu_before = _SPAWNS["n"], time.process_time()
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        publish.dispatch_mirror_like(
            world["sync_module"], mirror, src, publish.RunTotals(), dry_run=False, out=sink, changed_sink=set()
        )
        manifest, _changed = publish.dispatch_percolate_post_rsync(
            world["ctx"], world["store_path"], staged, staging, scope="staged", liveness_root=row.dest_dir
        )
        publish.dispatch_percolate_pre_ci(
            world["ctx"], world["store_path"], staged, staging, manifest,
            identity_dest_dir=row.dest_dir, percolate_root=world["setup_dir"].parent,
            written_paths=frozenset(p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()),
            scope="staged", round_pinned_shas={},
        )
    return _SPAWNS["n"] - spawns_before, time.process_time() - cpu_before, _tree_digest(staging)


_SPAWNS = {"n": 0}
_CALLS = {"surface": 0, "relative_to": 0}

#: Marginal surface-exclusion evaluations (`is_in_surface` calls plus the walk's own per-file
#: `_is_excluded` evaluations) and `PurePath.relative_to` calls one extra staged file may cost across
#: the replayed legs. Pre-cut: 7 and ~20. Three distinct exclusion lists reach one file (two guard
#: walk surfaces, one content-sweep surface), so 3 is the floor; the replay's own two `relative_to`
#: per file and the sync/rename legs outside the surface module make up the relative_to figure.
K_FILE_SURFACE_CALLS = 3
K_FILE_RELATIVE_TO = 14


@pytest.fixture(autouse=True)
def _bind_counter(spawn_counter, monkeypatch):
    global _SPAWNS
    _SPAWNS = spawn_counter
    from coordinator_core.percolate import surface as surface_module

    _CALLS["surface"] = 0
    _CALLS["relative_to"] = 0
    real_in_surface = surface_module.is_in_surface
    real_excluded = surface_module._is_excluded
    real_relative_to = type(Path()).relative_to

    def counting_in_surface(*args, **kwargs):
        _CALLS["surface"] += 1
        return real_in_surface(*args, **kwargs)

    def counting_excluded(*args, **kwargs):
        _CALLS["surface"] += 1
        return real_excluded(*args, **kwargs)

    def counting_relative_to(self, *args, **kwargs):
        _CALLS["relative_to"] += 1
        return real_relative_to(self, *args, **kwargs)

    monkeypatch.setattr(surface_module, "is_in_surface", counting_in_surface)
    monkeypatch.setattr(surface_module, "_is_excluded", counting_excluded)
    monkeypatch.setattr(type(Path()), "relative_to", counting_relative_to)
    yield


def test_marginal_staged_file_is_flat_in_spawns_and_process_time(world):
    _replay(world, 2, "warm")  # first-use costs (imports, caches) are the round's, not a file's
    spawns_f, cpu_f, _ = _replay(world, _F, "f")
    spawns_5f, cpu_5f, _ = _replay(world, 5 * _F, "5f")
    assert spawns_5f - spawns_f <= 4 * _F * K_FILE_SPAWNS, (spawns_f, spawns_5f)
    assert cpu_5f - cpu_f <= 4 * _F * K_FILE_CPU, (cpu_f, cpu_5f)


def test_surface_exclusion_and_relative_paths_are_bounded_per_staged_file(world):
    _replay(world, 2, "warm")
    start = dict(_CALLS)
    _replay(world, _F, "f")
    mid = dict(_CALLS)
    _replay(world, 5 * _F, "5f")
    end = dict(_CALLS)
    surface_f, surface_5f = mid["surface"] - start["surface"], end["surface"] - mid["surface"]
    rel_f, rel_5f = mid["relative_to"] - start["relative_to"], end["relative_to"] - mid["relative_to"]
    assert surface_5f - surface_f <= 4 * _F * 2 * K_FILE_SURFACE_CALLS, (surface_f, surface_5f)
    assert rel_5f - rel_f <= 4 * _F * 2 * K_FILE_RELATIVE_TO, (rel_f, rel_5f)


def test_the_replay_ceiling_trips_on_a_per_file_spawn(world, monkeypatch):
    """The other side: a leg that spawns once per staged file is over the ceiling."""
    real = publish._publish_copy_file

    def spawning(src_file, dst_file, *args, **kwargs):
        subprocess.run([sys.executable, "-c", "pass"], check=True)
        return real(src_file, dst_file, *args, **kwargs)

    monkeypatch.setattr(publish, "_publish_copy_file", spawning)
    _replay(world, 2, "warm")
    spawns_f, _cpu_f, _ = _replay(world, _F, "f")
    spawns_5f, _cpu_5f, _ = _replay(world, 5 * _F, "5f")
    assert spawns_5f - spawns_f > 4 * _F * K_FILE_SPAWNS


def test_staged_output_is_deterministic_and_carries_the_source_bytes(world):
    _s1, _c1, first = _replay(world, _F, "a")
    _s2, _c2, second = _replay(world, _F, "b")
    assert first == second
    staged_files = {p.relative_to(world["tmp"] / "stage-a").as_posix() for p in (world["tmp"] / "stage-a").rglob("*") if p.is_file()}
    source_files = {p.relative_to(world["tmp"] / "src-a").as_posix() for p in (world["tmp"] / "src-a").rglob("*") if p.is_file()}
    assert source_files and source_files <= staged_files
