"""`dispatch.land_run --params-file -` is refused when the run's params file exists."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

_RUN_ID = "warp-2026-12-02-sample-abc123-20261202T000000-def456"


class _Stdin:
    def __init__(self, payload: dict) -> None:
        self.buffer = io.BytesIO(json.dumps(payload).encode("utf-8"))


def _run(monkeypatch: pytest.MonkeyPatch, repo: Path, op: str, payload: dict):
    monkeypatch.setattr("sys.stdin", _Stdin(payload), raising=False)
    return _dispatch_argv(
        [op, "--params-file", "-", "--repo", str(repo)], str(repo), allow_warm=False
    )


def test_land_run_stdin_refused_naming_the_params_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = chan.params_path(tmp_path, _RUN_ID)
    assert path is not None
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")

    stdout, stderr, exit_code = _run(
        monkeypatch,
        tmp_path,
        "dispatch.land_run",
        {"run_id": _RUN_ID, "run_token": "x", "script_path": ""},
    )

    assert exit_code == 1
    assert stdout == ""
    message = json.loads(stderr.strip())["error"]["message"]
    assert str(path) in message
    assert f"--params-file {path}" in message


def test_land_run_stdin_unaffected_when_no_params_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, stderr, _ = _run(
        monkeypatch,
        tmp_path,
        "dispatch.land_run",
        {"run_id": _RUN_ID, "run_token": "x", "script_path": ""},
    )
    assert "refuses --params-file -" not in stderr


def test_other_ops_stdin_unaffected_when_params_file_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = chan.params_path(tmp_path, _RUN_ID)
    assert path is not None
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")

    stdout, stderr, exit_code = _run(monkeypatch, tmp_path, "ping", {})
    assert exit_code == 0, stderr
    assert json.loads(stdout)["result"]["ok"] is True
