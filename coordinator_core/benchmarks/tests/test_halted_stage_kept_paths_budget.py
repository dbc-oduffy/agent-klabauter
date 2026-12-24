"""The halted-stage benchmark seeds the records the stage path reads, measures it, and its exit code follows the bar."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import halted_stage_kept_paths_budget as bench
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process]

GLOB_DIR = "coordinator_core/ops/dispatch_emit"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, capture_output=True, text=True,
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _small_repo(root: Path, count: int = 3) -> list:
    _git(root, "init", "-q")
    paths = []
    for i in range(count):
        rel = f"{GLOB_DIR}/m{i}.py"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"x = {i}\n", encoding="utf-8")
        paths.append(rel)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "head")
    return paths


def test_tracked_paths_refuses_a_repo_with_too_few_paths(tmp_path: Path) -> None:
    _small_repo(tmp_path, 2)

    with pytest.raises(RuntimeError, match="tracks 2 paths, need 3"):
        bench.tracked_paths(tmp_path, 3)


def test_seeded_halted_run_keeps_a_blob_that_differs_from_head(tmp_path: Path) -> None:
    paths = _small_repo(tmp_path)

    run_id = bench.seed_halted_run(tmp_path, paths)

    record = tmp_path / "state" / "warp" / run_id
    kept = json.loads((record / "kept.json").read_text())["chunks"]["X1"]["paths"]
    withheld = json.loads((record / "halted.json").read_text())["run_artifacts"]["withheld"]
    assert sorted(kept) == sorted(withheld) == sorted(paths)
    for rel in paths:
        assert kept[rel] != _git(tmp_path, "rev-parse", f"HEAD:{rel}")
        assert _git(tmp_path, "cat-file", "-t", kept[rel]) == "blob"


def test_seeded_own_delta_records_every_path_and_returns_the_head_bytes(tmp_path: Path) -> None:
    paths = _small_repo(tmp_path)

    heads = bench.seed_own_delta(tmp_path, "ask-20261211T000000-0ddead", paths)

    record = tmp_path / "state" / "warp" / "ask-20261211T000000-0ddead"
    evicted = json.loads((record / "evicted.json").read_text())
    delta = json.loads((record / "withheld-own-delta.json").read_text())["paths"]
    manifest = json.loads((record / "manifest.json").read_text())
    assert sorted(evicted) == sorted(delta) == sorted(manifest["review_declared_paths"]) == sorted(paths)
    for rel in paths:
        assert heads[rel] == (tmp_path / rel).read_bytes()
        assert delta[rel]["base"] == _git(tmp_path, "rev-parse", f"HEAD:{rel}")
        assert delta[rel]["blob"] != delta[rel]["base"]
        assert _git(tmp_path, "cat-file", "-t", delta[rel]["blob"]) == "blob"


def test_measure_refuses_fewer_than_five_samples() -> None:
    with pytest.raises(ValueError, match="samples must be >= 5"):
        bench.measure(samples=4)


@pytest.mark.parametrize(("median", "limit", "code"), [(120.0, 500.0, 0), (499.9, 500.0, 0), (500.0, 500.0, 1), (1500.0, 500.0, 1)])
def test_exit_code_follows_the_assert_under_bar(monkeypatch, capsys, median, limit, code) -> None:
    monkeypatch.setattr(bench, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(bench, "measure", lambda *a, **k: {"process_ms": median, "samples": 5})

    assert bench.main(["--assert-under-ms", str(limit)]) == code
    assert f"process_ms: {median}" in capsys.readouterr().out


def test_no_bar_means_a_measurement_only_run_exits_zero(monkeypatch) -> None:
    monkeypatch.setattr(bench, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(bench, "measure", lambda *a, **k: {"process_ms": 9999.0, "samples": 5})

    assert bench.main([]) == 0


def test_children_cpu_is_a_non_negative_figure_where_the_os_exposes_it() -> None:
    value = bench.children_cpu_ms()

    assert value is None or value >= 0.0


def test_measure_over_a_small_repo_reaches_the_kept_blob_read_and_prints_every_figure(tmp_path: Path) -> None:
    _small_repo(tmp_path)

    result = bench.measure(samples=5, kept_paths=3, source_root=tmp_path)

    assert result["samples"] == 5 and len(result["sample_process_ms"]) == 5
    assert result["process_ms"] > 0.0
    assert result["kept_paths"] == 3
    assert "git_spawns" in result and "pure_python_object_reads" in result
    assert result["pure_python_object_reads"] > 0  # the stage restored the own delta and read the kept blobs in process
