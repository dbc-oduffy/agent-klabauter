"""The publish-cost falsifier is live at base."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import percolate_publish_git_native_cost as bench

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]


def test_the_source_change_touches_exactly_the_requested_files(tmp_path: Path) -> None:
    fixture = bench.build_fixture(tmp_path / "fx", 60)
    before = fixture["sha"]
    after = bench.change_source(fixture["src"], 3, fixture["plugins"])
    diff = subprocess.run(
        ["git", "-C", str(fixture["src"]), "diff", "--name-only", before, after],
        capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.split()
    assert len(diff) == 3 and all(name.endswith(".py") for name in diff)


def test_an_in_process_caller_hands_the_round_child_a_benchmark_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_INVOCATION_ORIGIN", raising=False)
    seen: list[str | None] = []

    def fail_round(_cmd, _cwd, log_dir: Path, label: str) -> dict:
        seen.append(os.environ.get("COORDINATOR_INVOCATION_ORIGIN"))
        (log_dir / f"{label}.err").write_text("", encoding="utf-8")
        return {"rc": 1}

    monkeypatch.setattr(bench, "_tree_cpu_s", fail_round)
    with pytest.raises(RuntimeError):
        bench._measured_round(tmp_path, "cold", "a" * 40, 1, 0.0)
    assert seen == ["benchmark"]
    assert "COORDINATOR_INVOCATION_ORIGIN" not in os.environ


def test_the_falsifier_is_live_at_base_and_its_gate_caches_warm(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = bench.main(["--json", "--files", "60", "--changed", "3", "--workdir", str(tmp_path / "round")])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    cold, warm = result["cold"], result["warm"]
    for row in (cold, warm):
        assert row["per_file_worktree_writes"] > 0, "the base copies every file into the staging tree"
        assert row["git_spawns"] > 0 and row["publish_cpu_s"] > 0 and row["reference_fetch_checkout_cpu_s"] > 0
    assert result["falsifier_live"] is True
    assert cold["ast_parse_calls"] > 0
    assert warm["ast_parse_calls"] < cold["ast_parse_calls"], "a warm round re-parses only what changed"
    assert warm["changed_files"] < cold["changed_files"]
