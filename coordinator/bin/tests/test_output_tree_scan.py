"""Tests for output-tree-scan.py."""
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

_SPEC = importlib.util.spec_from_file_location(
    "output_tree_scan", Path(__file__).resolve().parents[1] / "output-tree-scan.py"
)
scan = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scan)


def _fill(d: Path, names):
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_text("x")


def test_reports_only_trees_over_threshold(tmp_path):
    _fill(tmp_path / "docs/plans", [f"2026-01-{i:02d}-a{i}.md" for i in range(1, 29)]
          + [f"2026-02-{i:02d}-b{i}.md" for i in range(1, 33)])
    _fill(tmp_path / "docs/small", [f"2026-01-0{i}-x.md" for i in range(1, 6)])
    rows = scan.scan_repo(tmp_path)
    assert [r["tree"] for r in rows] == ["docs/plans"]
    assert rows[0]["count"] == 60


def test_threshold_boundary_is_strictly_greater(tmp_path):
    _fill(tmp_path / "a", [f"2026-01-01-{i}.md" for i in range(50)])
    assert scan.scan_repo(tmp_path) == []
    _fill(tmp_path / "a", ["2026-01-01-extra.md"])
    assert len(scan.scan_repo(tmp_path)) == 1


def test_ask_compact_timestamp_names_count(tmp_path):
    _fill(tmp_path / "docs/delivery", [f"ask-20261102T1815{i:02d}-8a04cf.md" for i in range(60)])
    rows = scan.scan_repo(tmp_path)
    assert rows[0]["tree"] == "docs/delivery"
    assert rows[0]["writer_hint"] == "prefix:ask-"


def test_naming_mix_reports_undated_stems(tmp_path):
    _fill(tmp_path / "t", [f"2026-01-01-{i}.md" for i in range(55)] + ["README.md", "INDEX.md"])
    mix = scan.scan_repo(tmp_path)[0]["naming_mix"]
    assert mix == {"dated": 55, "undated": 2, "mixed": True}


def test_skips_excluded_dirs_and_depth(tmp_path):
    names = [f"2026-01-01-{i}.md" for i in range(60)]
    for skip in (".git", "node_modules", "scratch", "state/warp"):
        _fill(tmp_path / skip, names)
    _fill(tmp_path / "a/b/c/d", names)  # depth 4
    _fill(tmp_path / "a/b/c", names)  # depth 3
    assert [r["tree"] for r in scan.scan_repo(tmp_path)] == ["a/b/c"]


def _fake_machine_local(tmp_path, monkeypatch, stdout: str, rc: int) -> Path:
    """Install a logging stand-in for `_machine_local.py`; returns the call log path."""
    home, log = tmp_path / "settings", tmp_path / "calls.log"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "_machine_local.py").write_text(
        "import sys\n"
        f"with open({str(log)!r}, 'a') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.exit({rc})\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return log


@pytest.mark.parametrize("rc", [0, 2])
def test_fleet_roots_reads_every_repo_with_one_process(tmp_path, monkeypatch, rc):
    for name in ("alpha", "beta"):
        (tmp_path / name / ".git").mkdir(parents=True)
    (tmp_path / "container").mkdir()
    values = {
        "repos.beta": str(tmp_path / "beta"),
        "repos.alpha": str(tmp_path / "alpha"),
        "repos.alias": str(tmp_path / "alpha"),
        "repos.container": str(tmp_path / "container"),
        "other.key": str(tmp_path / "beta"),
    }
    log = _fake_machine_local(tmp_path, monkeypatch, json.dumps(values), rc)
    assert scan.fleet_roots()[1:] == [tmp_path / "alpha", tmp_path / "beta"]
    assert log.read_text().splitlines() == ["dump"]


@pytest.mark.parametrize("stdout", ["", "not json", "[]", "{}"])
def test_fleet_roots_refuses_output_that_is_not_a_json_object(tmp_path, monkeypatch, stdout):
    _fake_machine_local(tmp_path, monkeypatch, stdout, 0)
    with pytest.raises(SystemExit, match="machine-local dump"):
        scan.fleet_roots()


def test_yaml_output_parses(tmp_path):
    _fill(tmp_path / "t", [f"2026-01-01-{i}.md" for i in range(51)])
    out = tmp_path / "out" / "scan.yaml"
    assert scan.main(["--root", str(tmp_path), "--out", str(out)]) == 0
    data = yaml.safe_load(out.read_text())
    assert set(data[0]) == {"repo", "tree", "count", "naming_mix", "writer_hint"}
    assert data[0]["tree"] == "t"


def test_the_machine_local_reader_is_found_in_the_agent_coordinator_settings_home(tmp_path, monkeypatch):
    log = _fake_machine_local(tmp_path, monkeypatch, "{}", 0)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / "settings").rename(tmp_path / ".agent-coordinator-settings")
    assert scan._machine_local("dump") == "{}"
    assert log.read_text().split() == ["dump"]
