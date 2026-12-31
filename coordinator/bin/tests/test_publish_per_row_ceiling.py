"""The per-row publish legs cost a constant for each added row: nothing round-invariant is redone per row.

`dispatch_percolate_post_rsync` and `run_pre_sync_gates` each run once per row. The marginal cost of an
added row is pinned in spawns (exact), store parses (exact) and process time (generous, load-invariant),
so a round-wide constant recomputed on every row fails here even though each row's cost is constant.

Run: python -m pytest coordinator/bin/tests/test_publish_per_row_ceiling.py -q
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import time
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: Marginal spawns an added row may cost, per function.
K_SPAWNS = 0
#: Marginal store parses an added row may cost in `dispatch_percolate_post_rsync`.
K_STORE_PARSES = 0
#: Marginal process seconds an added row may cost, per function. Measured before the hoist the
#: post_rsync leg cost >= 0.05s of store parse per row on a two-file staging tree; after it the
#: marginal row costs under 0.03s.
K_CPU_POST_RSYNC = 0.04
K_CPU_PRE_SYNC_GATES = 0.25
_ROWS = 8


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_per_row_ceiling_under_test", _BIN_DIR / "publish.py")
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


def _git(repo: Path, *args: str) -> str:
    result = git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        capture_output=True, check=True, text=True, creationflags=_NO_WINDOW,
    )
    return result.stdout.strip()


def _measure(counter: dict, run_rows, rows: int) -> "tuple[int, float]":
    """Spawns and process seconds `run_rows(rows)` spent."""
    spawns_before, cpu_before = counter["n"], time.process_time()
    run_rows(rows)
    return counter["n"] - spawns_before, time.process_time() - cpu_before


def _assert_flat(counter: dict, run_rows, k_cpu: float) -> None:
    run_rows(1)  # warm: first-use costs (imports, caches) are the round's, not a row's
    spawns_one, cpu_one = _measure(counter, run_rows, 1)
    spawns_many, cpu_many = _measure(counter, run_rows, _ROWS)
    assert spawns_many - spawns_one <= (_ROWS - 1) * K_SPAWNS, (spawns_one, spawns_many)
    assert cpu_many - cpu_one <= (_ROWS - 1) * k_cpu, (cpu_one, cpu_many)


@pytest.fixture
def post_rsync_world(tmp_path, klabauter_mirror_registry):
    root, _rung = publish._resolve_percolate_root_and_rung(override=None)
    setup_dir = root / "setup"
    store_path = publish.locate_percolate_store(setup_dir)
    engine_agent_klabauter = publish._import_agent_klabauter_percolate()
    from coordinator_core.percolate.store import load_store

    store = load_store(store_path)
    ctx = publish.PercolateEngineContext(
        engine_agent_klabauter=engine_agent_klabauter, store=store, accepts_written_paths=publish._engine_accepts_written_paths(engine_agent_klabauter)
    )
    rows = [
        publish.parse_target_row(r)
        for r in publish._load_rows(setup_dir, target_filter="", err=io.StringIO())
    ]
    resolvable = []
    for row in rows:
        try:
            engine_agent_klabauter.resolve_target(store, row.name)
        except KeyError:
            continue
        resolvable.append(row)
    assert len(resolvable) >= 2, "the registry resolves too few rows to pin a per-row ceiling"
    return ctx, store_path, resolvable, tmp_path


def _post_rsync_runner(world):
    ctx, store_path, rows, tmp_path = world

    def run_rows(count: int) -> None:
        for index in range(count):
            row = rows[index % len(rows)]
            staging = tmp_path / f"stage-{index}-{row.name}"
            staging.mkdir(exist_ok=True)
            (staging / "README.md").write_text("hello\n", encoding="utf-8")
            (staging / "a.py").write_text("x = 1\n", encoding="utf-8")
            staged = publish.ResolvedTarget(
                name=row.name, mode=row.mode, source_dir=row.source_dir, dest_dir=staging,
                native_slugs=row.native_slugs, allowlist=row.allowlist, source_map=row.source_map,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                publish.dispatch_percolate_post_rsync(
                    ctx, store_path, staged, staging, scope="staged", liveness_root=row.dest_dir
                )

    return run_rows


def test_post_rsync_marginal_row_is_flat_in_spawns_and_process_time(post_rsync_world, spawn_counter):
    _assert_flat(spawn_counter, _post_rsync_runner(post_rsync_world), K_CPU_POST_RSYNC)


def test_post_rsync_parses_the_store_once_per_round(post_rsync_world, monkeypatch):
    """Both sides: the shared load reaches the engine's `load_store` once for N rows, and an edited store reloads."""
    ctx, store_path, _rows, _tmp = post_rsync_world
    run_percolate_globals = ctx.engine_agent_klabauter.run_percolate.__globals__
    real_load_store = run_percolate_globals["load_store"]
    parses = {"n": 0}

    def counting_load_store(path):
        parses["n"] += 1
        return real_load_store(path)

    monkeypatch.setitem(run_percolate_globals, "load_store", counting_load_store)
    publish._ROUND_STORE_CACHE.clear()
    run_rows = _post_rsync_runner(post_rsync_world)
    run_rows(1)
    parses_one = parses["n"]
    run_rows(_ROWS)
    assert parses["n"] - parses_one <= (_ROWS - 1) * K_STORE_PARSES
    assert parses_one == 1

    # The swap is scoped: the engine's own loader is back after every call.
    assert run_percolate_globals["load_store"] is counting_load_store

    # A changed store file is a different cache key, so it is parsed again.
    key = next(iter(publish._ROUND_STORE_CACHE))
    publish._ROUND_STORE_CACHE[(key[0], key[1] + 1, key[2])] = publish._ROUND_STORE_CACHE.pop(key)
    before = parses["n"]
    run_rows(1)
    assert parses["n"] == before + 1


def test_shared_store_load_hands_each_caller_a_private_copy(post_rsync_world):
    ctx, store_path, _rows, _tmp = post_rsync_world
    publish._ROUND_STORE_CACHE.clear()
    with publish._round_shared_store_load(ctx.engine_agent_klabauter):
        loader = ctx.engine_agent_klabauter.run_percolate.__globals__["load_store"]
        first = loader(store_path)
        first["base"] = "mutated"
        second = loader(store_path)
    assert second["base"] != "mutated"


@pytest.fixture
def pre_sync_world(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q")
    for index in range(_ROWS):
        (src / f"row{index}").mkdir()
        (src / f"row{index}" / "f.py").write_text(f"v = {index}\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    sha = _git(src, "rev-parse", "HEAD")
    monkeypatch.setattr(publish, "_round_pin_source_sha", lambda *a, **k: sha)
    publish._MATERIALIZED_REF_CACHE.clear()
    yield tmp_path, src
    publish._cleanup_shadow_roots(tuple(publish._MATERIALIZED_REF_CACHE.values()))
    publish._MATERIALIZED_REF_CACHE.clear()


def test_pre_sync_gates_marginal_row_is_flat_in_spawns_and_process_time(pre_sync_world, spawn_counter):
    tmp_path, src = pre_sync_world
    pins: "dict[str, str]" = {}

    def run_rows(count: int) -> None:
        for index in range(count):
            dest = tmp_path / f"dest-{index}"
            dest.mkdir(exist_ok=True)
            target = publish.ResolvedTarget(name=f"row-{index}", mode="mirror", source_dir=src, dest_dir=dest)
            sink = io.StringIO()
            result = publish.run_pre_sync_gates(
                target, tmp_path, True, None, publish.RunTotals(), dry_run=True,
                round_pinned_shas=pins, out=sink, err=sink,
            )
            assert result.proceed, sink.getvalue()

    _assert_flat(spawn_counter, run_rows, K_CPU_PRE_SYNC_GATES)
