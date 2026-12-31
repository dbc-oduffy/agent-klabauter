"""Test-referencer widening of wave rows' writes at emit time."""
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.test_caller_widen import widen_waves
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from pathlib import Path

MOD = "pkg/sub/mod.py"


def _row(rid, writes, body: str = "") -> WaveRow:
    return WaveRow(id=rid, title=rid, surface="s", writes=list(writes), reads=[], depends_on=[], body=body)


def _grep(output):
    calls = []

    def run(pattern, pathspecs):
        calls.append((pattern, pathspecs))
        return output

    run.calls = calls
    return run


def test_row_gets_module_test_referencers() -> None:
    grep = _grep(
        "pkg/tests/test_a.py:from pkg.sub.mod import f\n"
        "pkg/tests/test_b.py:import pkg.sub.mod\n"
        "pkg/tests/test_c.py:from pkg.sub import mod\n"
        "pkg/tests/test_other.py:from pkg.sub.modx import f\n"
    )
    [[row]] = widen_waves([[_row("A", [MOD])]], grep)
    assert row.writes == [MOD, "pkg/tests/test_a.py", "pkg/tests/test_b.py", "pkg/tests/test_c.py"]
    assert len(grep.calls) == 1


def test_referencer_another_same_wave_row_writes_is_excluded_and_named() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\n")
    wave = [_row("A", [MOD], body="b"), _row("B", ["pkg/tests/test_a.py"])]
    [[a, b]] = widen_waves([wave], grep)
    assert a.writes == [MOD]
    assert "## Tests that exercise the code you change" in a.body and a.body.startswith("b")
    assert "Outside your writes: run, do not edit:\n- `pkg/tests/test_a.py`" in a.body
    assert b.writes == ["pkg/tests/test_a.py"] and b.body == ""


def test_referencer_written_by_row_in_another_wave_is_not_added() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\n")
    waves = [[_row("A", [MOD])], [_row("B", ["pkg/tests/test_a.py"])]]
    [[a], [b]] = widen_waves(waves, grep)
    assert a.writes == [MOD]
    assert "Outside your writes: run, do not edit:\n- `pkg/tests/test_a.py`" in a.body
    assert b.writes == ["pkg/tests/test_a.py"]


def test_add_writes_false_keeps_writes_and_appends_the_section() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\n")
    [[a]] = widen_waves([[_row("A", [MOD])]], grep, add_writes=False)
    assert a.writes == [MOD]
    assert "## Tests that exercise the code you change" in a.body


def test_dependent_rows_in_two_waves_reaching_one_test_widen_the_later_row_only() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\npkg/tests/test_a.py:import pkg.sub.other\n")
    waves = [[_row("A", [MOD])], [_row("B", ["pkg/sub/other.py"])]]
    [[a], [b]] = widen_waves(waves, grep)
    assert a.writes == [MOD]
    assert "Outside your writes: run, do not edit:\n- `pkg/tests/test_a.py`" in a.body
    assert b.writes == ["pkg/sub/other.py", "pkg/tests/test_a.py"]


def test_two_rows_in_one_wave_reaching_one_test_widen_the_later_row_only() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\npkg/tests/test_a.py:import pkg.sub.other\n")
    [[a, b]] = widen_waves([[_row("A", [MOD]), _row("B", ["pkg/sub/other.py"])]], grep)
    assert a.writes == [MOD]
    assert b.writes == ["pkg/sub/other.py", "pkg/tests/test_a.py"]


def test_a_golden_two_rows_reach_goes_to_the_later_row_only() -> None:
    grep = _grep(
        "pkg/tests/test_a.py:from pkg.sub.mod import f\npkg/tests/test_a.py:import pkg.sub.other\n"
        'pkg/tests/test_a.py:G = "fixtures" / "x-fixture.golden.mjs"\n'
    )
    [[a], [b]] = widen_waves([[_row("A", [MOD])], [_row("B", ["pkg/sub/other.py"])]], grep)
    assert a.writes == [MOD]
    assert b.writes == ["pkg/sub/other.py", "pkg/tests/test_a.py", "pkg/tests/fixtures/x-fixture.golden.mjs"]


_GOLDEN_LINE = (
    'pkg/tests/test_a.py:_GOLDEN_PATH = Path(__file__).parent / "fixtures" / "x-fixture.golden.mjs"\n'
)
GOLDEN = "pkg/tests/fixtures/x-fixture.golden.mjs"


def test_row_gets_the_golden_its_covering_test_names() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\n" + _GOLDEN_LINE)
    [[row]] = widen_waves([[_row("A", [MOD])]], grep)
    assert row.writes == [MOD, "pkg/tests/test_a.py", GOLDEN]
    assert len(grep.calls) == 1


def test_golden_named_by_a_test_not_covering_the_module_is_not_added() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub import other\n" + _GOLDEN_LINE)
    waves = [[_row("A", [MOD])]]
    assert widen_waves(waves, grep) == waves


def test_golden_another_same_wave_row_writes_is_not_added() -> None:
    grep = _grep("pkg/tests/test_a.py:from pkg.sub.mod import f\n" + _GOLDEN_LINE)
    [[a, b]] = widen_waves([[_row("A", [MOD]), _row("B", [GOLDEN])]], grep)
    assert a.writes == [MOD, "pkg/tests/test_a.py"]
    assert b.writes == [GOLDEN]


def test_no_modules_means_no_grep_and_no_change() -> None:
    grep = _grep("x")
    waves = [[_row("A", ["pkg/tests/test_a.py", "doc.md"])]]
    assert widen_waves(waves, grep) == waves
    assert grep.calls == []


def test_failed_grep_widens_nothing() -> None:
    waves = [[_row("A", [MOD])]]
    assert widen_waves(waves, _grep(None)) == waves


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_git_grep_pattern_finds_referencers_in_a_real_repo(tmp_path: Path) -> None:
    def git(*a) -> None:
        git_setup.run(
            ["git", *a],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "pkg" / "tests").mkdir()
    (tmp_path / "pkg" / "sub" / "mod.py").write_text("x = 1\n")
    (tmp_path / "pkg" / "tests" / "test_a.py").write_text("from pkg.sub.mod import x\n")
    (tmp_path / "pkg" / "tests" / "test_b.py").write_text("from pkg.sub import other\n")
    git("init", "-q")
    git("add", ".")
    from coordinator_core.ops.dispatch_emit import test_import_table

    test_import_table.rebuild(tmp_path)
    waves = emit._widen_waves_with_test_referencers([[_row("A", [MOD])]], tmp_path)
    assert waves[0][0].writes == [MOD, "pkg/tests/test_a.py"]


def test_no_table_asks_git_once_and_schedules_a_build(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from coordinator_core.git import run as git_run
    from coordinator_core.ops.dispatch_emit import test_import_table

    scheduled, asked = [], []
    monkeypatch.setattr(test_import_table, "schedule_refresh", lambda root: scheduled.append(root))
    hit = SimpleNamespace(timed_out=False, returncode=0, stdout="pkg/tests/test_a.py:from pkg.sub.mod import x\n")
    monkeypatch.setattr(git_run, "run_git", lambda argv, **kw: asked.append(argv[0]) or hit)
    waves = emit._widen_waves_with_test_referencers([[_row("A", [MOD])]], tmp_path)
    assert waves[0][0].writes == [MOD, "pkg/tests/test_a.py"]
    assert asked == ["grep"] and scheduled == [tmp_path]
