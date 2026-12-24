"""node_start_count over canned worker reports; no process is started."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import node_start_count, process_load
from coordinator_core.testing import node_starts

_TEST = "t/test_a.py::test_one"


def _report(**changes) -> dict:
    report = {
        "hosts": 0, "native": 0, "served": 0, "native_by_file": {}, "native_by_product": {},
        "scripts_by_test": {_TEST: 3}, "outcomes": {_TEST: "passed"},
    }
    return {**report, **changes}


_BEFORE = _report(native=3, native_by_file={"t/test_a.py": 3})
_AFTER = _report(hosts=1, served=3)


def _runner(before, after, seen: list | None = None):
    """A stand-in for the pytest run that writes each side's canned worker reports."""

    def run(argv, env, cwd) -> dict:
        arguments = Path(argv[-1].removeprefix("@")).read_text(encoding="utf-8").split()
        mode = env.get(node_starts.MODE_VAR)
        if seen is not None:
            seen.append((argv, mode, arguments))
        reports = before if mode == "count" else after
        if isinstance(reports, str):
            return {"unmeasured": reports}
        for index, report in enumerate(reports):
            path = Path(env[node_starts.REPORT_VAR]) / f"node-starts-gw{index}-1.json"
            path.write_text(json.dumps(report), encoding="utf-8")
        return {"processes": 10 if mode == "count" else 4}

    return run


def _main(capsys, before, after, argv=(), seen=None) -> tuple:
    code = node_start_count.main(list(argv), run=_runner(before, after, seen))
    return code, json.loads(capsys.readouterr().out)


def test_green_runs_one_command_twice_and_reports_both_sides(capsys, monkeypatch) -> None:
    monkeypatch.setenv(node_starts.MODE_VAR, "native")
    seen: list = []
    code, out = _main(capsys, [_BEFORE], [_AFTER], seen=seen)
    assert (code, out["verdict"], out["same_outcomes"]) == (0, "green", True)
    assert (out["before"]["native"], out["before"]["processes"]) == (3, 10)
    assert (out["after"]["hosts"], out["after"]["served"], out["after"]["processes"]) == (1, 3, 4)
    assert [mode for _, mode, _ in seen] == ["count", None]
    assert seen[0][0] == seen[1][0]
    assert seen[0][2] == list(node_start_count.DEFAULT_FILES)


def test_paths_given_replace_the_default_files(capsys) -> None:
    seen: list = []
    _main(capsys, [_BEFORE], [_AFTER], argv=["t/test_a.py"], seen=seen)
    assert seen[0][2] == ["t/test_a.py"]


def test_each_worker_may_have_its_own_host_and_native_start(capsys) -> None:
    worker = _report(hosts=1, native=1, native_by_file={"t/test_a.py": 1}, scripts_by_test={}, outcomes={})
    code, out = _main(capsys, [_BEFORE], [_AFTER, worker])
    assert (code, out["after"]["hosts"]) == (0, 2)


@pytest.mark.parametrize(
    "after, same, named",
    [
        (_report(hosts=1, native=2, native_by_file={"t/test_a.py": 2}), True, "t/test_a.py started node"),
        (_report(hosts=2), True, "2 node hosts"),
        (_report(hosts=1, outcomes={_TEST: "failed"}), False, "outcomes differ"),
        (_report(hosts=1, scripts_by_test={_TEST: 2}), False, "script counts differ"),
        (_report(hosts=1, outcomes={"t/test_a.py::test_two": "passed"}), False, _TEST),
    ],
    ids=["file-over-limit", "two-hosts", "changed-outcome", "fewer-scripts", "missing-test"],
)
def test_red(capsys, after, same, named) -> None:
    code, out = _main(capsys, [_BEFORE], [after])
    assert (code, out["verdict"], out["same_outcomes"]) == (1, "red", same)
    assert any(named in reason for reason in out["reasons"])


@pytest.mark.parametrize(
    "after, reason",
    [
        ([], "after: no report"),
        ([_report(outcomes={})], "after: no tests collected"),
        ([{"hosts": 1}], "after: unreadable report: KeyError"),
        ("command 0 exited 2", "after: command 0 exited 2"),
    ],
    ids=["no-report", "no-tests", "partial-report", "run-failed"],
)
def test_a_side_without_a_reading_is_unmeasured_never_green(capsys, after, reason) -> None:
    code, out = _main(capsys, [_BEFORE], after)
    assert (code, out["verdict"], out["same_outcomes"], out["after"]) == (3, "unmeasured", None, None)
    assert out["reasons"] == [reason]


def test_the_windows_run_keeps_a_failing_run_and_outlasts_the_default_timeout(monkeypatch) -> None:
    units: list = []
    monkeypatch.setattr(node_start_count.os, "name", "nt")
    monkeypatch.setattr(process_load, "run_unit", lambda unit: units.append(unit) or {"processes": 1})
    assert node_start_count._run_command(["py"], {}, ".") == {"processes": 1}
    command = units[0].commands[0]
    assert command.ok_rcs == (0, 1) and command.timeout_s >= 3600
