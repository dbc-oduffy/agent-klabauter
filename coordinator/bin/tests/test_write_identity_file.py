from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

_BIN_DIR = Path(__file__).parent.parent


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "write_identity_file_cli",
        _BIN_DIR / "write-identity-file.py",
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


def _install_fake_cc_invoke(monkeypatch, *, resolve_root=lambda: "/fake/agent-klabauter/root", invoke=None) -> None:
    fake = types.ModuleType("cc_invoke")
    fake.require_dispatch_engine_on_path = resolve_root  # type: ignore[attr-defined]
    fake.cc_invoke = invoke or (lambda op, params, root: {"exit_code": 0, "message": "ok"})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cc_invoke", fake)


def test_no_fields_exits_one_before_any_transport_call(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _mod.main(["--claude-home", "/some/home"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "at least one of --operator-name" in captured.err


def test_op_success_exits_zero_and_prints_message(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _invoke(op, params, root):
        assert op == "install.write_identity_file"
        assert params == {"claude_home": "/some/home", "fields": {"operator_name": "Dax"}}
        return {"exit_code": 0, "written": True, "path": "/some/home/.claude/coordinator-identity.yaml", "message": "wrote 1 field(s)"}

    _install_fake_cc_invoke(monkeypatch, invoke=_invoke)

    rc = _mod.main(["--claude-home", "/some/home", "--operator-name", "Dax"])

    assert rc == 0
    captured = capsys.readouterr()
    assert "wrote 1 field(s)" in captured.out


def test_op_error_exits_one_and_prints_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _install_fake_cc_invoke(
        monkeypatch,
        invoke=lambda op, params, root: {"exit_code": 1, "written": False, "path": "", "error": "boom"},
    )

    rc = _mod.main(["--claude-home", "/some/home", "--operator-name", "Dax"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "boom" in captured.err


def test_agent_klabauter_root_unresolvable_exits_two(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _raise_resolve():
        raise RuntimeError("no engine root")

    _install_fake_cc_invoke(monkeypatch, resolve_root=_raise_resolve)

    rc = _mod.main(["--claude-home", "/some/home", "--operator-name", "Dax"])

    assert rc == 2
    captured = capsys.readouterr()
    assert "engine route:" in captured.err
    assert "write-identity-file did not" in captured.err
    assert "no engine root" not in captured.err


def test_a_dispatch_runtime_error_with_no_engine_cause_keeps_its_own_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _invoke(op, params, root):
        raise RuntimeError("op refused: claude_home is read-only")

    _install_fake_cc_invoke(monkeypatch, invoke=_invoke)

    rc = _mod.main(["--claude-home", "/some/home", "--operator-name", "Dax"])

    assert rc == 2
    captured = capsys.readouterr()
    assert "op refused: claude_home is read-only" in captured.err
    assert "engine route:" not in captured.err
    assert "did not run" not in captured.err


def test_a_dispatch_timeout_says_the_write_may_have_completed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Timeout(RuntimeError):
        cause = "timed_out"
        may_have_completed = True

    def _invoke(op, params, root):
        raise _Timeout("cc_invoke: invoke timed out (op=install.write_identity_file) raw-detail-xyz")

    _install_fake_cc_invoke(monkeypatch, invoke=_invoke)

    rc = _mod.main(["--claude-home", "/some/home", "--operator-name", "Dax"])

    assert rc == 2
    captured = capsys.readouterr()
    assert "engine route:" in captured.err
    assert "may have completed" in captured.err
    assert "The work did not run." not in captured.err
    assert "raw-detail-xyz" not in captured.err


def test_both_fields_forwarded_in_one_call(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen = {}

    def _invoke(op, params, root):
        seen.update(params)
        return {"exit_code": 0, "message": "wrote 2 field(s)"}

    _install_fake_cc_invoke(monkeypatch, invoke=_invoke)

    rc = _mod.main(
        [
            "--claude-home", "/some/home",
            "--operator-name", "Dax",
            "--engagement-posture", "first-officer",
        ]
    )

    assert rc == 0
    assert seen["fields"] == {"operator_name": "Dax", "engagement_posture": "first-officer"}
