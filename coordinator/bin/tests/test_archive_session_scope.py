from __future__ import annotations

import importlib.util
import io
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_archive_session_scope_module():
    spec = importlib.util.spec_from_file_location(
        "archive_session_scope_test_module", _BIN_DIR / "archive-session-scope.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_archive_session_scope = _load_archive_session_scope_module()


def test_archive_session_missing_sid_exits_1():
    err = io.StringIO()
    with redirect_stderr(err):
        rc = _archive_session_scope.main(["archive-session", "--sid", ""])
    assert rc == 1
    assert "--sid required" in err.getvalue()


def test_archive_session_success_calls_archive_with_sid():
    fake_scope_mod = mock.MagicMock()
    fake_scope_mod.archive = mock.MagicMock(return_value=True)

    with mock.patch.object(
        _archive_session_scope, "require_colocated_engine_on_path", return_value="/fake/agent-klabauter/root"
    ):
        with mock.patch.dict(
            sys.modules, {"coordinator_core.session.scope": fake_scope_mod}
        ):
            rc = _archive_session_scope.main(["archive-session", "--sid", "sess-123"])

    assert rc == 0
    fake_scope_mod.archive.assert_called_once_with("sess-123")


def test_archive_session_false_return_is_non_fatal():
    fake_scope_mod = mock.MagicMock()
    fake_scope_mod.archive = mock.MagicMock(return_value=False)

    with mock.patch.object(
        _archive_session_scope, "require_colocated_engine_on_path", return_value="/fake/agent-klabauter/root"
    ):
        with mock.patch.dict(
            sys.modules, {"coordinator_core.session.scope": fake_scope_mod}
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = _archive_session_scope.main(["archive-session", "--sid", "sess-123"])

    assert rc == 0
    assert "non-fatal" in err.getvalue()


def test_archive_session_raising_is_non_fatal():
    fake_scope_mod = mock.MagicMock()
    fake_scope_mod.archive = mock.MagicMock(side_effect=RuntimeError("boom"))

    with mock.patch.object(
        _archive_session_scope, "require_colocated_engine_on_path", return_value="/fake/agent-klabauter/root"
    ):
        with mock.patch.dict(
            sys.modules, {"coordinator_core.session.scope": fake_scope_mod}
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = _archive_session_scope.main(["archive-session", "--sid", "sess-123"])

    assert rc == 0
    assert "boom" in err.getvalue()


class _RootMiss(RuntimeError):
    cause = "not_found"


def test_archive_session_agent_klabauter_root_unresolvable_is_non_fatal():
    with mock.patch.object(
        _archive_session_scope,
        "require_colocated_engine_on_path",
        side_effect=_RootMiss("no agent-klabauter checkout found"),
    ):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = _archive_session_scope.main(["archive-session", "--sid", "sess-123"])

    assert rc == 0
    text = err.getvalue()
    assert "engine route:" in text
    assert "was not found" in text
    assert "The session was not archived" in text
    assert "no agent-klabauter checkout found" not in text
