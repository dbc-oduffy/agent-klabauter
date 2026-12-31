"""Argument handling and JSON shape of the falsifier/close timing harness, on trivial commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import falsifier_close_timing as timing


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "check it.py"
    path.write_text(body, encoding="utf-8")
    return path


def _lines(capsys: pytest.CaptureFixture) -> list:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.spawns_process
@pytest.mark.parametrize("code", [0, 1])
def test_a_falsifier_that_ran_is_a_timing_whatever_it_exits(
    tmp_path: Path, capsys: pytest.CaptureFixture, code: int
) -> None:
    script = _script(tmp_path, f"import sys\nprint('first')\nprint(sys.argv[1])\nprint()\nsys.exit({code})\n")

    assert timing.main(["--falsifier", str(script), "--tree", str(tmp_path)]) == 0

    [row] = _lines(capsys)
    assert row["name"] == "check it.py" and row["exit_code"] == code and row["timing"] is True, row
    assert row["last_line"] == tmp_path.resolve().as_posix(), row
    assert row["wall_seconds"] > 0, row


@pytest.mark.spawns_process
def test_an_instrument_error_exit_is_not_a_timing(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    script = _script(tmp_path, "import sys\nsys.exit(2)\n")

    assert timing.main(["--falsifier", str(script), "--tree", str(tmp_path)]) == 1

    [row] = _lines(capsys)
    assert row["exit_code"] == 2 and row["timing"] is False and row["last_line"] == "", row


@pytest.mark.spawns_process
def test_a_falsifier_past_the_limit_has_no_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _script(tmp_path, "import time\ntime.sleep(30)\n")
    monkeypatch.setattr(timing, "FALSIFIER_LIMIT_S", 0.5)

    assert timing.main(["--falsifier", str(script), "--tree", str(tmp_path)]) == 1

    [row] = _lines(capsys)
    assert row["exit_code"] is None and row["timing"] is False, row
    assert row["last_line"] == "falsifier timed out", row


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--falsifier", "x.py"],
        ["--tree", "."],
        ["--close", "--tree", "."],
        ["--close", "--falsifier", "x.py", "--tree", "."],
    ],
)
def test_a_mode_with_missing_or_mixed_arguments_is_refused(argv: list) -> None:
    with pytest.raises(SystemExit) as exit_info:
        timing.main(argv)
    assert exit_info.value.code == 2


def test_a_missing_script_or_tree_is_refused(tmp_path: Path) -> None:
    script = _script(tmp_path, "")
    for argv in (
        ["--falsifier", str(tmp_path / "absent.py"), "--tree", str(tmp_path)],
        ["--falsifier", str(script), "--tree", str(tmp_path / "absent")],
    ):
        with pytest.raises(SystemExit) as exit_info:
            timing.main(argv)
        assert exit_info.value.code == 2


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_landing_and_the_no_script_close_are_each_measured(tmp_path: Path) -> None:
    landing, close = timing.measure_close_variant(tmp_path, "instant")

    for row, name in ((landing, "landing"), (close, "close")):
        assert row["name"] == name and row["falsifier"] == "instant", row
        assert row["exit_code"] == 0, row
        assert row["wall_seconds"] > 0 and row["process_seconds"] > 0, row
        assert row["host"] and row["process"] == "warm", row
    assert landing["engine_status"] == "indeterminate", landing
