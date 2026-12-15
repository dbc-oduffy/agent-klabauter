"""dispatch.land_run refuses a cancelled run before the byte gate or any commit; a resumed or otherwise-halted run lands."""

from __future__ import annotations

import pytest

import coordinator_core.lifecycle as lifecycle
from coordinator_core.ops.dispatch_emit import halted_run, land_byte_gate, land_run, run_cancel
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

_RUN = "cancelrun"
_SIZING = "state/sizings/2026-11/2026-11-15-foo.yaml"


@pytest.fixture
def landing(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    calls = {"admit": 0, "body": 0}
    monkeypatch.setattr(lifecycle, "main_worktree_root", lambda repo_root: tmp_path)

    class _Admit:
        def __enter__(self):
            calls["admit"] += 1

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(land_byte_gate, "admit", lambda *a, **k: _Admit())

    def body(*a, **k):
        calls["body"] += 1
        return {"committed": True}

    monkeypatch.setattr(land_run, "_dispatch_admitted", body)
    return calls


def _halt(root, kind: str) -> None:
    halted_run.write_halt_marker(record_dir(root, _RUN), halted=kind, sizing_rel=_SIZING)


def test_cancelled_run_is_refused_before_gate_and_commit(tmp_path, landing):
    _halt(tmp_path, run_cancel.CANCELLED)

    reply = land_run._dispatch({"run_id": _RUN}, tmp_path)

    assert reply["refused"] == "cancelled" and reply["cancelled"] is True
    assert _RUN in reply["error"]
    assert landing == {"admit": 0, "body": 0}


def test_resumed_run_lands(tmp_path, landing):
    _halt(tmp_path, run_cancel.CANCELLED)
    assert halted_run.mark_resumed(record_dir(tmp_path, _RUN)) is True

    reply = land_run._dispatch({"run_id": _RUN}, tmp_path)

    assert reply == {"committed": True}
    assert landing == {"admit": 1, "body": 1}


def test_other_halt_kind_lands(tmp_path, landing):
    _halt(tmp_path, "criterion_not_met")

    reply = land_run._dispatch({"run_id": _RUN}, tmp_path)

    assert reply == {"committed": True}


def test_run_without_marker_lands(tmp_path, landing):
    assert land_run._dispatch({"run_id": _RUN}, tmp_path) == {"committed": True}
