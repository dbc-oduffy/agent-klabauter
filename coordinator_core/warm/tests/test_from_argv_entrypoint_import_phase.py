"""An `invoke.from_argv` dispatch spans its entrypoint script's cold load in an import phase.

A caller deadline passed mid-load fences the handler out (retry-safe); an entrypoint this process
already execed writes no marker.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import invoke_from_argv
from coordinator_core.warm import breadcrumb, dispatch_ack, server

_MSG = {"method": "invoke.from_argv", "params": {"entrypoint": "baton-assemble", "argv": ["apply", "spinoff"]}}


@pytest.fixture()
def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda engine_root=None: tmp_path)
    monkeypatch.setattr("coordinator_core.warm.engine_root.current_engine_clone", lambda: tmp_path)
    return dispatch_ack.journal_dir_under(tmp_path)


def test_unloaded_entrypoint_loads_under_a_marker(
    journal: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(invoke_from_argv, "entrypoint_is_loaded", lambda params: False)
    seen: list = []
    monkeypatch.setattr(invoke_from_argv, "preload_entrypoint", lambda params: seen.append(params))
    assert server._import_op_module(dict(_MSG), str(tmp_path / "dispatch-claims"), "9-9") is True
    assert seen == [_MSG["params"]]
    assert dispatch_ack.abandon_import_phase(journal, "9-9") is False


def test_caller_deadline_mid_entrypoint_load_fences_the_handler(
    journal: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fenced: list = []
    monkeypatch.setattr(invoke_from_argv, "entrypoint_is_loaded", lambda params: False)
    monkeypatch.setattr(
        invoke_from_argv,
        "preload_entrypoint",
        lambda params: fenced.append(dispatch_ack.abandon_import_phase(journal, "9-9")),
    )
    assert server._import_op_module(dict(_MSG), str(tmp_path / "dispatch-claims"), "9-9") is False
    assert fenced == [True]


def test_loaded_entrypoint_writes_no_marker_and_does_not_preload(
    journal: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(invoke_from_argv, "entrypoint_is_loaded", lambda params: True)

    def boom(params):
        raise AssertionError("preload must not run for a loaded entrypoint")

    monkeypatch.setattr(invoke_from_argv, "preload_entrypoint", boom)
    assert server._import_op_module(dict(_MSG), str(tmp_path / "dispatch-claims"), "9-9") is True
    assert not Path(journal).exists()


def test_a_non_from_argv_frame_never_touches_the_entrypoint_seam(
    journal: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(params):
        raise AssertionError("entrypoint seam must not run for another method")

    monkeypatch.setattr(invoke_from_argv, "entrypoint_is_loaded", boom)
    msg = {"method": "test.other_op", "params": {"entrypoint": "baton-assemble"}}
    assert server._import_op_module(msg, str(tmp_path / "dispatch-claims"), "9-9") is True
    assert not Path(journal).exists()
