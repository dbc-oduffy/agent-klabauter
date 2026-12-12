"""Tests for running-job-custody.py. The verdict is injected; nothing is spawned."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_BIN = Path(__file__).resolve().parents[1]
_cli_spec = importlib.util.spec_from_file_location(
    "running_job_custody_under_test", _BIN / "running-job-custody.py"
)
assert _cli_spec is not None and _cli_spec.loader is not None
cli = importlib.util.module_from_spec(_cli_spec)
sys.modules[_cli_spec.name] = cli
_cli_spec.loader.exec_module(cli)

_sd_spec = importlib.util.spec_from_file_location(
    "session_detach_for_custody_cli", _BIN / "lib" / "session_detach.py"
)
assert _sd_spec is not None and _sd_spec.loader is not None
sd = importlib.util.module_from_spec(_sd_spec)
sys.modules[_sd_spec.name] = sd
_sd_spec.loader.exec_module(sd)


def _row(pid, ppid, image, create=1.0):
    return sd._host().ProcRow(pid, ppid, create, 0, 0, image)


def _chain(*images):
    """Rows pid 100.. where each is the child of the next; the first is 'me'."""
    return [
        _row(100 + i, 101 + i if i + 1 < len(images) else 0, img, create=10.0 - i)
        for i, img in enumerate(images)
    ]


def _verdict(rows):
    def verdict():
        return sd.custody_verdict(100, proc_table=lambda: rows, platform="win32")

    return verdict


def test_codex_ancestor_is_refused(capsys):
    rc = cli.main([], _verdict(_chain("python.exe", "codex.exe", "explorer.exe")))
    assert rc == 2
    assert capsys.readouterr().out.strip() == "REFUSED session-child"


def test_clear_ancestor_is_not_a_child(capsys):
    rc = cli.main([], _verdict(_chain("python.exe", "explorer.exe")))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "NOT-A-CHILD"


def test_claude_ancestor_is_not_a_child(capsys):
    rc = cli.main([], _verdict(_chain("python.exe", "claude.exe", "explorer.exe")))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "NOT-A-CHILD"


def test_table_read_failure_is_not_a_child(capsys):
    def boom():
        raise OSError("no table")

    def verdict():
        return sd.custody_verdict(100, proc_table=boom, platform="win32")

    rc = cli.main([], verdict)
    assert rc == 0
    assert capsys.readouterr().out.strip() == "NOT-A-CHILD"


def test_argv_is_not_an_interface(capsys):
    def verdict():
        raise AssertionError("verdict called")

    rc = cli.main(["--help"], verdict)
    assert rc == 1
    err = capsys.readouterr()
    assert err.out == ""
    assert err.err.strip() == "usage: running-job-custody.py"
