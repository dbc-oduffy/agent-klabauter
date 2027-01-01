"""`--export-run` passes a testless or collection-error child's exit code through."""
from __future__ import annotations

import subprocess
import sys

from coordinator_core.ops.dispatch_emit import acceptance_gate as ag
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


def _done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["x"], rc, out, err)


def _drive(monkeypatch, tmp_path, capsys, runs: list):
    """Run `main --export-run` with `run_in_export` answering `runs` in order; returns (code, err, out, call count)."""
    calls: list = []

    def fake(root, run_id, paths, argv, overrides=None):
        calls.append(argv)
        return runs.pop(0)

    monkeypatch.setattr(cov, "own_delta", lambda root, run_id, paths: ([], {}))
    monkeypatch.setattr(cov, "run_in_export", fake)
    record = cov.measured_rev_record_path(tmp_path, "r")
    record.parent.mkdir(parents=True)
    record.write_text('{"paths": []}', encoding="utf-8")
    code = cov.main(["--export-run", "--run-id", "r", "--repo-root", str(tmp_path), "--", sys.executable, "-c", "pass"])
    captured = capsys.readouterr()
    return code, captured.err, captured.out, len(calls)


def test_a_collection_error_is_never_demoted_to_infra(monkeypatch, tmp_path, capsys):
    out = "ERROR collecting tests/test_x.py\n1 error in 0.1s\n"
    code, err, _o, calls = _drive(monkeypatch, tmp_path, capsys, [_done(2, out=out)])
    assert calls == 1 and code == 2 and cov.EXPORT_INFRA_LINE not in err
    assert ag.acceptance_stage({"exit": code, "tail": err}) == "test"


def test_a_targeted_run_that_fails_without_a_test_keeps_its_exit_code(monkeypatch, tmp_path, capsys):
    code, err, _o, calls = _drive(monkeypatch, tmp_path, capsys, [_done(1, err="boom\n")])
    assert calls == 1 and code == 1 and cov.EXPORT_INFRA_LINE not in err
