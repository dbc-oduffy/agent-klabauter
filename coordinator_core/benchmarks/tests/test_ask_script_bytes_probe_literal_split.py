"""`ask_script_bytes_probe --literal-split`: the unhoisted split script the headroom test measures, by component and repeated text."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.benchmarks import ask_script_bytes_probe as probe

# The script quotes the throwaway home path once (example-retrieval-repo degraded line); two quarantines differ by that length.
_HOME_PATH_SLACK = 400


def _test_side_total(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    return len(probe.compose_in_run_commit_split("literal_text", None, monkeypatch).encode("utf-8"))


def test_total_matches_the_headroom_test_composition_within_the_home_path(monkeypatch: pytest.MonkeyPatch) -> None:
    out = probe.literal_split()
    assert abs(out["total"] - _test_side_total(monkeypatch)) <= _HOME_PATH_SLACK


def test_an_ambient_plugin_root_does_not_move_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    clean = probe.literal_split()["total"]
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", os.path.dirname(os.path.dirname(probe.__file__)))
    assert abs(probe.literal_split()["total"] - clean) <= _HOME_PATH_SLACK


def test_the_arm_leaves_the_environment_as_it_found_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/sentinel-root")
    before = dict(os.environ)
    probe.literal_split()
    assert dict(os.environ) == before


def test_the_row_lists_components_and_repeated_text() -> None:
    out = probe.literal_split(top=3)
    assert set(out) == {"total", "components", "repeated_blocks", "repeated_lines"}
    assert 0 < len(out["components"]) <= 3
    assert all(r["count"] > 1 for r in out["repeated_lines"] + out["repeated_blocks"])


def test_repeated_lines_counts_only_whole_lines_at_or_over_the_floor() -> None:
    long = "x" * 40
    rows = probe.repeated_lines(f"{long}\n  {long}\nshort\nshort\n{long}y\n")
    assert rows == [{"bytes": 40, "count": 2, "saved": 40, "head": long}]


def test_main_prints_the_row_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert probe.main(["--literal-split"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["total"] > 0
