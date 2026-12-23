
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from coordinator_core.search import census  # noqa: E402
from coordinator_core.search.engine import Unanswerable  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_FIND = shutil.which("find")
# Windows ships an unrelated `find.exe`; a bare "find" argv reaches it, so run the resolved path.
_HAS_FIND = _FIND is not None and "system32" not in _FIND.lower()


def _real_find(args, cwd):
    proc = subprocess.run(
        [_FIND] + args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        # An MSYS find launched from a native process glob-expands `*.txt` without this.
        env=dict(os.environ, MSYS="noglob"),
        **no_console_creationflags(),
    )
    return sorted(line for line in proc.stdout.splitlines() if line)


def _census_run(spec, cwd):
    # Below the operand, census joins with the host separator; `find` always prints "/".
    return sorted(p.replace(os.sep, "/") for p in census.run(spec, cwd=cwd))


def _fixture_tree(tmp_path):
    (tmp_path / "a.txt").write_text("a\n")
    (tmp_path / "b.txt").write_text("b\n")
    (tmp_path / "c.log").write_text("c\n")
    (tmp_path / ".hidden.txt").write_text("hidden\n")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "d.txt").write_text("d\n")
    (sub / "e.log").write_text("e\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    return tmp_path


@pytest.mark.skipif(not _HAS_FIND, reason="real `find` binary not on PATH")
class TestCensusMatchesRealFind:
    def test_bare_path_all_entries_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", "."])
        got = _census_run(spec, tmp_path)
        want = _real_find(["."], cwd=tmp_path)
        assert got == want

    def test_name_glob_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", ".", "-name", "*.txt"])
        got = _census_run(spec, tmp_path)
        want = _real_find([".", "-name", "*.txt"], cwd=tmp_path)
        assert got == want
        assert got

    def test_type_f_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", ".", "-type", "f"])
        got = _census_run(spec, tmp_path)
        want = _real_find([".", "-type", "f"], cwd=tmp_path)
        assert got == want

    def test_name_and_type_f_combined_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(
            ["find", ".", "-name", "*.txt", "-type", "f"]
        )
        got = _census_run(spec, tmp_path)
        want = _real_find([".", "-name", "*.txt", "-type", "f"], cwd=tmp_path)
        assert got == want

    def test_hidden_files_included_like_real_find(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", ".", "-name", ".hidden.txt"])
        got = _census_run(spec, tmp_path)
        want = _real_find([".", "-name", ".hidden.txt"], cwd=tmp_path)
        assert got == want
        assert got

    def test_empty_result_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", ".", "-name", "*.nope"])
        got = _census_run(spec, tmp_path)
        want = _real_find([".", "-name", "*.nope"], cwd=tmp_path)
        assert got == want == []

    def test_named_subdirectory_matches(self, tmp_path):
        _fixture_tree(tmp_path)
        spec = census.parse_find_census_segment(["find", "sub", "-type", "f"])
        got = _census_run(spec, tmp_path)
        want = _real_find(["sub", "-type", "f"], cwd=tmp_path)
        assert got == want


class TestCensusNeverChangesProcessFolder:
    @pytest.fixture(autouse=True)
    def _no_chdir(self, tmp_path, monkeypatch):
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.chdir(other)

        def _refuse(path):
            raise AssertionError("os.chdir called: %r" % path)

        monkeypatch.setattr(census.os, "chdir", _refuse)

    @pytest.mark.parametrize("operand", [".", "docs", "./docs", "docs/", "ABSOLUTE"])
    def test_prints_paths_relative_to_the_operand(self, tmp_path, operand):
        root = tmp_path / "repo"
        (root / "docs" / "deep" / "er").mkdir(parents=True)
        (root / "docs" / "deep" / "er" / "a.md").write_text("a\n")
        if operand == "ABSOLUTE":
            operand = str(root / "docs")
        spec = census.FindCensusSpec(path=operand, only_files=True)

        got = census.run(spec, cwd=str(root))

        below = ["docs", "deep", "er"] if operand == "." else ["deep", "er"]
        assert got == [os.path.join(operand, *below) + "/a.md"]

    def test_two_threads_each_get_their_own_folder(self, tmp_path):
        for name in ("one", "two"):
            (tmp_path / name / "docs").mkdir(parents=True)
            for i in range(50):
                (tmp_path / name / "docs" / ("%s-%d" % (name, i))).write_text("x\n")
        spec = census.FindCensusSpec(path="docs", only_files=True)

        before = os.getcwd()
        together = Barrier(2, timeout=30)

        def _many(name):
            runs = []
            for _ in range(20):
                together.wait()
                runs.append(census.run(spec, cwd=str(tmp_path / name)))
                assert os.getcwd() == before
            return runs

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(zip(("one", "two"), pool.map(_many, ("one", "two"))))

        for name, runs in results.items():
            want = sorted("docs/%s-%d" % (name, i) for i in range(50))
            assert all(sorted(run) == want for run in runs)
        assert os.getcwd() == before


class TestCensusDeclinesUncertifiedShapes:

    def test_type_d_declines(self, tmp_path):
        _fixture_tree(tmp_path)
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(["find", ".", "-type", "d"])

    def test_exec_declines(self, tmp_path):
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(["find", ".", "-exec", "rm", "{}", ";"])

    def test_redirection_declines(self, tmp_path):
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(["find", ".", "2>/dev/null"])

    def test_substitution_declines(self, tmp_path):
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(["find", "$(pwd)"])

    def test_unrecognized_predicate_declines(self, tmp_path):
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(["find", ".", "-maxdepth", "1"])

    def test_multiple_name_declines(self, tmp_path):
        with pytest.raises(Unanswerable):
            census.parse_find_census_segment(
                ["find", ".", "-name", "*.txt", "-name", "*.log"]
            )

    def test_nonexistent_path_declines(self, tmp_path):
        spec = census.parse_find_census_segment(["find", "does-not-exist"])
        with pytest.raises(Unanswerable):
            census.run(spec, cwd=tmp_path)

    def test_walk_budget_exceeded_declines(self, tmp_path, monkeypatch):
        _fixture_tree(tmp_path)
        monkeypatch.setattr(census, "WALK_BUDGET_ENTRIES", 0)
        spec = census.parse_find_census_segment(["find", "."])
        with pytest.raises(Unanswerable):
            census.run(spec, cwd=tmp_path)
