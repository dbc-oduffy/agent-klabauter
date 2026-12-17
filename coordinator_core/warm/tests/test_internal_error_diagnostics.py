"""INTERNAL_ERROR replies carry error.data and the traceback is logged by request id."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from coordinator_core.warm import idle, lifecycle, server, telemetry
from coordinator_core.warm.tests.test_server_loop import _FakeVersionState, _frame

pytestmark = [pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(server._engine_landing, "tree_moved_since_import", lambda root: False)
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    yield
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def _deep_open_missing(path: str) -> None:
    open(path)


def _deep_filenameless() -> None:
    raise FileNotFoundError(2, "No such file or directory")


def _fake_op_open(msg, *, caller=None):
    _deep_open_missing("/definitely/not/here.txt")


def _fake_op_nameless(msg, *, caller=None):
    _deep_filenameless()


def _serve(dispatch, tmp_path: Path, request_id: int = 7) -> dict:
    written: list[bytes] = []
    server._serve_line(
        _frame(id_=request_id, method="dispatch.test_leg"),
        write=written.append,
        version_state=_FakeVersionState(),
        server_sha="x",
        close_listener=lambda: None,
        drain=lambda: None,
        release_in_flight=lambda: None,
        dispatch=dispatch,
        engine_root=tmp_path,
    )
    return json.loads(written[0])


def test_filename_carried_and_frames_name_the_raiser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)
    err = _serve(_fake_op_open, tmp_path)["error"]
    assert err["code"] == server.INTERNAL_ERROR
    assert err["message"].startswith("internal error: FileNotFoundError(")
    assert "\n" not in err["message"]
    data = err["data"]
    assert data["type"] == "FileNotFoundError"
    assert data["errno"] == 2
    assert data["filename"] == "/definitely/not/here.txt"
    assert data["op"] == "dispatch.test_leg"
    assert any(":_deep_open_missing:" in f for f in data["frames"])
    assert any(f.startswith("coordinator_core/warm/tests/test_internal_error_diagnostics.py:") for f in data["frames"])
    assert len(data["frames"]) <= 8


def test_filenameless_error_is_attributable_via_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)
    err = _serve(_fake_op_nameless, tmp_path)["error"]
    data = err["data"]
    assert data["filename"] is None
    assert data["errno"] == 2
    assert any(":_deep_filenameless:" in f for f in data["frames"])
    assert err["message"] == "internal error: FileNotFoundError(2, 'No such file or directory')"


def test_traceback_logged_keyed_by_request_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)
    _serve(_fake_op_nameless, tmp_path, request_id=4242)
    rows = [json.loads(line) for line in (tmp_path / telemetry.INTERNAL_ERROR_LOG_FILENAME).read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["request_id"] == 4242
    assert rows[0]["op"] == "dispatch.test_leg"
    assert "_deep_filenameless" in rows[0]["traceback"]
    assert "Traceback (most recent call last)" in rows[0]["traceback"]


def test_a_failing_log_write_still_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(**kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(telemetry, "record_internal_error", _boom)
    err = _serve(_fake_op_nameless, tmp_path)["error"]
    assert err["code"] == server.INTERNAL_ERROR
    assert err["data"]["type"] == "FileNotFoundError"


def test_filename2_and_bytes_filename_are_decoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)

    def _op(msg, *, caller=None):
        raise FileNotFoundError(2, "No such file or directory", b"/a/src", None, "/a/dst")

    data = _serve(_op, tmp_path)["error"]["data"]
    assert data["filename"] == "/a/src"
    assert data["filename2"] == "/a/dst"


def test_non_oserror_still_carries_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)

    def _op(msg, *, caller=None):
        raise ValueError("bug")

    err = _serve(_op, tmp_path)["error"]
    assert err["message"] == "internal error: ValueError('bug')"
    assert err["data"]["type"] == "ValueError"
    assert err["data"]["errno"] is None
    assert err["data"]["filename"] is None


def test_the_internal_error_log_rolls_one_generation_past_its_cap(tmp_path, monkeypatch):
    from coordinator_core.warm import telemetry as tel

    log = tmp_path / tel.INTERNAL_ERROR_LOG_FILENAME
    monkeypatch.setattr(tel, "internal_error_log_path", lambda engine_root=None: log)
    monkeypatch.setattr(tel, "INTERNAL_ERROR_LOG_MAX_BYTES", 10)
    log.write_text("x" * 50, encoding="utf-8")
    tel.record_internal_error(request_id=7, op="o", error_type="E", traceback_text="tb")
    assert (tmp_path / (log.name + ".1")).read_text(encoding="utf-8") == "x" * 50
    assert '"request_id": 7' in log.read_text(encoding="utf-8")
