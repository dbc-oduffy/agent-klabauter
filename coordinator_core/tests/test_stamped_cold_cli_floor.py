"""Falsifier: on a stamped engine copy with no warm server, each assembler brief CLI serves
in one interpreter under its high-water; an unstamped copy refuses its own dispatch.

Measures process time and spawn count only (never wall clock). Run serially:
    python -m pytest coordinator_core/tests/test_stamped_cold_cli_floor.py -m cadence -p no:randomly
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks.process_time import (
    IS_WINDOWS,
    single_invocation_tree_process_time,
)
from coordinator_core.tests._stamped_engine_fixture import (
    build_engine_copy,
    cold_cli_env,
    spawn_path_env,
)
from coordinator_core.tests.test_assembler_cli_boundary_budget import (
    GATE_HARD_CEILING_MS,
    GATE_SAMPLES_PER_BRIEF,
    GATE_TOTAL_PROCESS_TIME_CEILING_MS,
    GATE_TOTAL_PROCS_CEILING,
    HIGH_WATER_PICKUP_MS,
    CHILD_PROCS,
    _seed_baton_repo,
    _seed_pickup_repo,
    _seed_wsc_repo,
    _skip_reason_for_platform,
)

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_BRIEF_COUNT = 3
_PUBLISHED_ENGINE_KEY = "repos.agent_klabauter"
_SERVED_BY_ENV = "COORDINATOR_TEST_SERVED_BY"

_skip = _skip_reason_for_platform()
if _skip is not None:
    pytestmark.append(pytest.mark.skip(reason=_skip))


@pytest.fixture(scope="module")
def stamped_engine(tmp_path_factory) -> Path:
    return build_engine_copy(tmp_path_factory.mktemp("stamped-engine"), stamped=True)


@pytest.fixture(scope="module")
def unstamped_engine(tmp_path_factory) -> Path:
    return build_engine_copy(tmp_path_factory.mktemp("unstamped-engine"), stamped=False)


def _measure(cmd, repo, engine, out_dir: Path, tag: str, *, spawn_path: bool = False) -> dict:
    out = out_dir / f"{tag}.out"
    err = out_dir / f"{tag}.err"
    result = single_invocation_tree_process_time(
        cmd,
        cwd=str(repo),
        env=spawn_path_env(cold_cli_env(engine)) if spawn_path else cold_cli_env(engine),
        stdout_path=str(out),
        stderr_path=str(err),
    )
    result["stdout"] = out.read_text(encoding="utf-8", errors="replace")
    result["stderr"] = err.read_text(encoding="utf-8", errors="replace")
    return result


_BRIEFS = [
    ("pickup", _seed_pickup_repo, HIGH_WATER_PICKUP_MS),
    ("baton", _seed_baton_repo, None),
    ("wsc", _seed_wsc_repo, None),
]


@pytest.mark.parametrize("name,seed,high_water", _BRIEFS, ids=[b[0] for b in _BRIEFS])
def test_stamped_brief_serves_in_one_interpreter(name, seed, high_water, stamped_engine, tmp_path):
    repo, cmd = seed(tmp_path, stamped_engine / "coordinator" / "bin")
    spawn = _measure(cmd, repo, stamped_engine, tmp_path, f"{name}-spawn", spawn_path=True)
    assert spawn["rc"] == 0, f"{name} spawn path: rc={spawn['rc']} stderr={spawn['stderr'][:500]}"
    total_ms = 0.0
    total_procs = 0
    for i in range(GATE_SAMPLES_PER_BRIEF):
        r = _measure(cmd, repo, stamped_engine, tmp_path, f"{name}-{i}")
        assert r["rc"] == 0, f"{name}: rc={r['rc']} stderr={r['stderr'][:500]}"
        json.loads(r["stdout"])
        assert r["procs"] == spawn["procs"] - CHILD_PROCS, (
            f"{name}: in-process procs {r['procs']} != spawn-path procs {spawn['procs']} "
            f"minus the bootstrap child's {CHILD_PROCS}"
        )
        if name == "pickup":
            assert r["procs"] == (2 if IS_WINDOWS else 1)
        assert r["process_time_ms"] <= GATE_HARD_CEILING_MS, (
            f"{name}: {r['process_time_ms']}ms exceeds the {GATE_HARD_CEILING_MS}ms brightline"
        )
        assert high_water is None or r["process_time_ms"] <= high_water, (
            f"{name}: {r['process_time_ms']}ms exceeds high-water {high_water}ms"
        )
        total_ms += r["process_time_ms"]
        total_procs += r["procs"]
    assert total_ms <= GATE_TOTAL_PROCESS_TIME_CEILING_MS / _BRIEF_COUNT
    assert total_procs <= GATE_TOTAL_PROCS_CEILING / _BRIEF_COUNT


def test_unstamped_copy_refuses_its_own_dispatch(unstamped_engine, tmp_path):
    cmd = [sys.executable, "-m", "coordinator_core.invoke", "ping", "{}"]
    out, err = tmp_path / "direct.out", tmp_path / "direct.err"
    r = single_invocation_tree_process_time(
        cmd,
        cwd=str(tmp_path),
        env={**cold_cli_env(unstamped_engine), "PYTHONPATH": str(unstamped_engine)},
        stdout_path=str(out),
        stderr_path=str(err),
    )
    assert r["rc"] != 0
    assert "has no build stamp" in out.read_text(encoding="utf-8") + err.read_text(encoding="utf-8")
    assert r["procs"] == 1, f"unstamped: tree spawned {r['procs']} processes, expected 1"
    assert r["process_time_ms"] <= GATE_HARD_CEILING_MS


def _isolated_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    return home


def _seed_pickup_from(engine: Path, tmp_path: Path):
    seed = tmp_path / "seed"
    seed.mkdir()
    return _seed_pickup_repo(seed, engine / "coordinator" / "bin")


def test_launcher_of_an_unstamped_copy_runs_nothing_without_a_published_engine(
    unstamped_engine, tmp_path, monkeypatch
):
    _isolated_home(tmp_path, monkeypatch)
    repo, cmd = _seed_pickup_from(unstamped_engine, tmp_path)
    r = _measure(cmd, repo, unstamped_engine, tmp_path, "unstamped")
    assert r["rc"] != 0
    assert "did not run" in r["stderr"]
    assert not r["stdout"].strip()
    assert r["process_time_ms"] <= GATE_HARD_CEILING_MS


def test_launcher_of_an_unstamped_copy_is_served_by_the_published_engine_never_by_the_copy(
    stamped_engine, unstamped_engine, tmp_path, monkeypatch
):
    home = _isolated_home(tmp_path, monkeypatch)
    (home / "machine-local").mkdir()
    (home / "machine-local" / "registry.local.toml").write_text(
        f"\"{_PUBLISHED_ENGINE_KEY}\" = '{stamped_engine}'\n", encoding="utf-8"
    )
    served_by = tmp_path / "served-by"
    monkeypatch.setenv(_SERVED_BY_ENV, str(served_by))
    for engine in (stamped_engine, unstamped_engine):
        worker = engine / "coordinator_core" / "ipc.py"
        with worker.open("a", encoding="utf-8") as fh:
            fh.write(
                "\nimport os as _os\n"
                f"if _os.environ.get({_SERVED_BY_ENV!r}):\n"
                f"    with open(_os.environ[{_SERVED_BY_ENV!r}], 'a', encoding='utf-8') as _fh:\n"
                "        _fh.write(__file__ + '\\n')\n"
            )
    repo, cmd = _seed_pickup_from(unstamped_engine, tmp_path)
    r = _measure(cmd, repo, unstamped_engine, tmp_path, "published")
    assert r["rc"] == 0, r["stderr"]
    assert json.loads(r["stdout"])
    served = {Path(line).resolve() for line in served_by.read_text(encoding="utf-8").splitlines()}
    assert served == {(stamped_engine / "coordinator_core" / "ipc.py").resolve()}
