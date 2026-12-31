"""instrument_coverage: roots and match rule against the requirement's site census."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.verify_coverage import coverage
from coordinator_core.testing import git_setup
from coordinator_core.verify_coverage.contract import (
    COVERED,
    REQUIREMENT_SCOPE_UNDECLARED,
    SCOPE_SMALLER_THAN_REQUIREMENT,
    UNCHECKABLE,
)

LIKENESS = "mcp_server/batch_capture/likeness_score.py"
INSTRUMENT = 'ROOTS = ("gpu_sidecar", "tools/likeness-prototype")\n'
CMD = "git ls-files -- '*.py'"


def _scope(roots=("gpu_sidecar", "tools/likeness-prototype"), match=None, cmd=CMD):
    return {"sites_command": cmd, "roots": list(roots), "match": match}


def _with_sites(monkeypatch, stdout: str):
    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: (stdout, ""))


def test_roots_missing_the_production_judge_is_scope_smaller(monkeypatch, tmp_path):
    _with_sites(monkeypatch, f"gpu_sidecar/judge.py\n{LIKENESS}\n")
    report = coverage.instrument_coverage(INSTRUMENT, "census.py", _scope(), tmp_path)
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["missed_sites"] == [LIKENESS]
    assert report["instrument_roots"] == ["gpu_sidecar", "tools/likeness-prototype"]


def test_roots_reaching_every_site_is_covered(monkeypatch, tmp_path):
    _with_sites(monkeypatch, f"gpu_sidecar/judge.py\n{LIKENESS}\n")
    source = 'ROOTS = ("gpu_sidecar", "mcp_server")\n'
    report = coverage.instrument_coverage(source, "census.py", _scope(roots=("mcp_server",)), tmp_path)
    assert report["verdict"] == COVERED
    assert report["missed_sites"] == []


def test_declared_root_the_instrument_does_not_carry_earns_no_credit(monkeypatch, tmp_path):
    _with_sites(monkeypatch, f"{LIKENESS}\n")
    report = coverage.instrument_coverage(
        INSTRUMENT, "census.py", _scope(roots=("mcp_server", "gpu_sidecar")), tmp_path
    )
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["instrument_roots"] == ["gpu_sidecar", "tools/likeness-prototype"]


def test_instrument_without_root_constants_is_uncheckable(monkeypatch, tmp_path):
    _with_sites(monkeypatch, f"{LIKENESS}\n")
    report = coverage.instrument_coverage("x = 1\n", "census.py", _scope(roots=("mcp_server",)), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert "ROOT*/SEARCH_*" in report["detail"]
    assert report["requirement_sites"] == [LIKENESS]


@pytest.mark.parametrize(
    "source, filename",
    [("x = 1\n", "i.py"), ("def (:\n", "i.py"), ("echo hi\n", "i.sh")],
)
def test_valid_scope_lists_its_sites_whatever_the_instrument_declares(monkeypatch, tmp_path, source, filename):
    _with_sites(monkeypatch, f"{LIKENESS}\n")
    report = coverage.instrument_coverage(source, filename, _scope(), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert report["requirement_sites"] == [LIKENESS]
    assert report["missed_sites"] == []


def test_unreadable_census_is_named_beside_the_missing_constant(monkeypatch, tmp_path):
    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: (None, "printed no site"))
    report = coverage.instrument_coverage("x = 1\n", "i.py", _scope(), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert report["requirement_sites"] == []
    assert "ROOT*/SEARCH_*" in report["detail"]
    assert "printed no site" in report["detail"]


@pytest.mark.parametrize(
    "source",
    [
        'ROOTS = ["a", "b"]\n',
        'ROOT = "a"\nROOT_B = "b"\n',
        'SEARCH_PATHS: tuple = ("a", "b")\n',
        'from pathlib import Path\nROOTS = (Path("a"), Path("b"))\n',
    ],
)
def test_root_constant_shapes_are_read(monkeypatch, tmp_path, source):
    _with_sites(monkeypatch, "a/x.py\nb/y.py\n")
    report = coverage.instrument_coverage(source, "i.py", _scope(roots=("a",)), tmp_path)
    assert report["verdict"] == COVERED
    assert set(report["instrument_roots"]) >= {"a"}


def test_non_literal_root_constant_is_not_read(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "b/y.py\n")
    source = 'import os\nROOTS = (os.environ["R"],)\n'
    report = coverage.instrument_coverage(source, "i.py", _scope(roots=("b",)), tmp_path)
    assert report["verdict"] == UNCHECKABLE


def test_match_rule_missing_a_site_path_and_content_is_a_miss(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py:3:sparse = 1\ngpu_sidecar/b.py:9:dense = 2\n")
    report = coverage.instrument_coverage(
        INSTRUMENT, "i.py", _scope(match=r"sparse"), tmp_path
    )
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["missed_sites"] == ["gpu_sidecar/b.py"]


def test_match_rule_matching_path_or_file_content_is_covered(monkeypatch, tmp_path):
    (tmp_path / "gpu_sidecar").mkdir()
    (tmp_path / "gpu_sidecar" / "b.py").write_text("x = 'Status.FAILED'\n", encoding="utf-8")
    _with_sites(monkeypatch, "gpu_sidecar/a_judge.py\ngpu_sidecar/b.py\n")
    report = coverage.instrument_coverage(
        INSTRUMENT, "i.py", _scope(match=r"_judge|FAILED"), tmp_path
    )
    assert report["verdict"] == COVERED


def test_site_output_shapes_are_normalised(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "./gpu_sidecar/a.py\ngpu_sidecar\\b.py:4:x\n" + str(tmp_path / "gpu_sidecar" / "c.py") + "\n")
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(), tmp_path)
    assert report["verdict"] == COVERED
    assert report["requirement_sites"] == ["gpu_sidecar/a.py", "gpu_sidecar/b.py", "gpu_sidecar/c.py"]


def test_no_scope_is_requirement_scope_undeclared(tmp_path):
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", None, tmp_path)
    assert report["verdict"] == REQUIREMENT_SCOPE_UNDECLARED
    assert "falsifier.requirement_scope" in report["detail"] and "UNCHECKABLE" in report["detail"]


@pytest.mark.parametrize(
    "scope, source, filename",
    [
        ({"sites_command": "rm -rf x", "roots": ["a"]}, INSTRUMENT, "i.py"),
        ({"roots": ["a"]}, INSTRUMENT, "i.py"),
        (_scope(), "def (:\n", "i.py"),
        (_scope(), "echo hi\n", "i.sh"),
    ],
)
def test_unreadable_inputs_are_uncheckable_never_covered(tmp_path, scope, source, filename):
    report = coverage.instrument_coverage(source, filename, scope, tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert report["detail"]


def test_empty_census_is_uncheckable(monkeypatch, tmp_path):
    monkeypatch.setattr(coverage, "_run_sites", lambda command, root: (None, "printed no site"))
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert report["requirement_sites"] == []


def _git_repo(path: Path, files: list[str]) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "init", "-q"], cwd=path, check=True, creationflags=flags)
    for rel in files:
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
    git_setup.run(["git", "add", "-A"], cwd=path, check=True, creationflags=flags)


def test_real_census_run_through_the_production_entry(tmp_path):
    _git_repo(tmp_path, ["gpu_sidecar/judge.py", LIKENESS])
    report = coverage.instrument_coverage(INSTRUMENT, "census.py", _scope(cmd="git ls-files"), tmp_path)
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["missed_sites"] == [LIKENESS]
    covered = coverage.instrument_coverage(
        'ROOTS = ("gpu_sidecar", "mcp_server")\n', "census.py", _scope(cmd="git ls-files"), tmp_path
    )
    assert covered["verdict"] == COVERED


def test_census_run_is_one_spawn_under_the_process_budget(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=f"gpu_sidecar/a.py\n{LIKENESS}\n", stderr="")

    monkeypatch.setattr(coverage.subprocess, "run", fake_run)
    start = time.process_time()
    report = coverage.instrument_coverage(INSTRUMENT, "census.py", _scope(cmd="git ls-files"), tmp_path)
    elapsed = time.process_time() - start
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert len(calls) == 1
    assert elapsed < 0.2


def test_match_rule_is_read_from_the_instrument_ast_when_declared_match_differs(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py:3:sparse = 1\ngpu_sidecar/b.py:9:dense = 2\n")
    source = 'ROOTS = ("gpu_sidecar",)\nMATCH = "sparse"\n'
    report = coverage.instrument_coverage(source, "i.py", _scope(match=r"sparse|dense"), tmp_path)
    assert report["instrument_match"] == "sparse"
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["missed_sites"] == ["gpu_sidecar/b.py"]


def test_instrument_match_wider_than_declared_still_answers_to_the_declared_rule(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py:3:sparse = 1\ngpu_sidecar/b.py:9:dense = 2\n")
    source = 'import re\nROOTS = ("gpu_sidecar",)\nSITE_PATTERN = re.compile("sparse|dense")\n'
    report = coverage.instrument_coverage(source, "i.py", _scope(match=r"sparse"), tmp_path)
    assert report["instrument_match"] == "sparse|dense"
    assert report["missed_sites"] == ["gpu_sidecar/b.py"]


def test_instrument_without_match_constant_reports_the_declared_match(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py:3:sparse = 1\n")
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(match="sparse"), tmp_path)
    assert report["instrument_match"] == "sparse"
    assert report["verdict"] == COVERED


def test_unparseable_match_constant_is_ignored(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py\n")
    source = 'ROOTS = ("gpu_sidecar",)\nMATCH = "("\n'
    report = coverage.instrument_coverage(source, "i.py", _scope(), tmp_path)
    assert report["instrument_match"] is None
    assert report["verdict"] == COVERED


def _no_shell(monkeypatch):
    real_which = coverage.shutil.which

    def which(name, *a, **k):
        return None if Path(name).name in ("bash", "sh") else real_which(name, *a, **k)

    monkeypatch.setattr(coverage.shutil, "which", which)
    spawned: list[str] = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        spawned.append(Path(argv[0]).name.lower())
        return real_run(argv, **kwargs)

    monkeypatch.setattr(coverage.subprocess, "run", run)
    return spawned


def test_pipeline_census_runs_without_bash_or_sh_on_path(monkeypatch, tmp_path):
    _git_repo(tmp_path, ["gpu_sidecar/judge.py", LIKENESS, "README.md"])
    spawned = _no_shell(monkeypatch)
    cmd = "git ls-files -- '*.py' 2>/dev/null | sort -u | head -n 5"
    report = coverage.instrument_coverage(INSTRUMENT, "census.py", _scope(cmd=cmd), tmp_path)
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["requirement_sites"] == ["gpu_sidecar/judge.py", LIKENESS]
    assert not {"bash", "sh", "bash.exe", "sh.exe"} & set(spawned)
    assert len(spawned) == 1


def test_and_or_sequence_runs_in_process(monkeypatch, tmp_path):
    _git_repo(tmp_path, ["gpu_sidecar/judge.py"])
    _no_shell(monkeypatch)
    cmd = "git rev-parse --verify -q nope-xyz && echo skipped ; git ls-files"
    report = coverage.instrument_coverage(INSTRUMENT, "census.py", _scope(cmd=cmd), tmp_path)
    assert report["verdict"] == COVERED
    assert report["requirement_sites"] == ["gpu_sidecar/judge.py"]


def test_head_missing_on_host_is_uncheckable_naming_the_head(monkeypatch, tmp_path):
    monkeypatch.setattr(coverage, "_resolve_exe", lambda name: None)
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(cmd="git ls-files"), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert "git" in report["detail"]


def test_refused_sites_command_spawns_nothing(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(coverage.subprocess, "run", boom)
    scope = {"sites_command": "git ls-files > out.txt", "roots": ["a"]}
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", scope, tmp_path)
    assert report["verdict"] == UNCHECKABLE


def test_match_scan_over_budget_is_uncheckable_not_covered(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py\ngpu_sidecar/b.py\n")
    monkeypatch.setattr(coverage, "MATCH_SCAN_BUDGET_S", -1.0)
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(match="sparse"), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert "match scan exceeded" in report["detail"]


def test_nested_quantifier_match_is_uncheckable_and_never_scanned(monkeypatch, tmp_path):
    _with_sites(monkeypatch, "gpu_sidecar/a.py\n")
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(match="(a+)+$"), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert "nested quantifier" in report["detail"]
    source = 'ROOTS = ("gpu_sidecar",)\nMATCH = "(a*)*b"\n'
    report = coverage.instrument_coverage(source, "i.py", _scope(), tmp_path)
    assert report["verdict"] == UNCHECKABLE
    assert report["requirement_sites"] == ["gpu_sidecar/a.py"]


def test_match_search_text_is_capped(monkeypatch, tmp_path):
    (tmp_path / "gpu_sidecar").mkdir()
    (tmp_path / "gpu_sidecar" / "a.py").write_text("x" * (coverage._MATCH_TEXT_CAP + 10) + "needle", encoding="utf-8")
    _with_sites(monkeypatch, "gpu_sidecar/a.py\n")
    report = coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(match="needle"), tmp_path)
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    (tmp_path / "gpu_sidecar" / "a.py").write_text("needle" + "x" * 100, encoding="utf-8")
    assert coverage.instrument_coverage(INSTRUMENT, "i.py", _scope(match="needle"), tmp_path)["verdict"] == COVERED
