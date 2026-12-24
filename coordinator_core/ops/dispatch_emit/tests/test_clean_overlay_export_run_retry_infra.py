"""`--export-run` runs its command once and returns that exit code, whether or not a test completed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

_NO_TEST = "ERROR: file or directory not found: x\n"


def _ran(returncode: int, text: str) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout="", stderr=text)


def _drive(monkeypatch, tmp_path: Path, ran) -> tuple:
    record = cov.measured_rev_record_path(tmp_path, "r")
    record.parent.mkdir(parents=True)
    record.write_text('{"paths": ["pkg/mine.py"]}', encoding="utf-8")
    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths, **_kw: (list(paths), {}))
    calls: list = []

    def fake_run(root, run_id, delta, command, overrides=None):
        calls.append(command)
        return ran

    monkeypatch.setattr(cov, "run_in_export", fake_run)
    code = cov.main(["--export-run", "--run-id", "r", "--repo-root", str(tmp_path), "--", sys.executable, "-c", "pass"])
    return code, len(calls)


def test_a_real_red_that_completed_a_test_is_not_retried(monkeypatch, tmp_path: Path, capsys) -> None:
    code, calls = _drive(monkeypatch, tmp_path, _ran(1, "1 failed in 0.01s\n"))

    assert code == 1 and calls == 1


def test_a_testless_run_is_passed_through(monkeypatch, tmp_path: Path, capsys) -> None:
    code, calls = _drive(monkeypatch, tmp_path, _ran(1, _NO_TEST))

    assert code == 1 and calls == 1
    assert _NO_TEST in capsys.readouterr().err
