"""Tests for coordinator_core.install.resolver_family."""
from __future__ import annotations

import sys
from pathlib import Path

from coordinator_core.install import resolver_family as rf


def test_required_forms_by_platform():
    assert rf.REQUIRED_FORMS(True) == ("", ".cmd", ".exe")
    assert rf.REQUIRED_FORMS(False) == ("",)


def test_windows_all_absent_reports_every_form(tmp_path):
    got = rf.missing_forms(tmp_path, ["resolve-coordinator-clone"], is_windows=True)
    assert [(m.name, m.form) for m in got] == [
        ("resolve-coordinator-clone", ""),
        ("resolve-coordinator-clone", ".cmd"),
        ("resolve-coordinator-clone", ".exe"),
    ]
    assert got[2].path == tmp_path / "resolve-coordinator-clone.exe"


def test_each_form_deleted_in_turn(tmp_path):
    name = "resolve-coordinator-clone"
    for form in ("", ".cmd", ".exe"):
        for f in ("", ".cmd", ".exe"):
            (tmp_path / f"{name}{f}").write_text("x")
        (tmp_path / f"{name}{form}").unlink()
        got = rf.missing_forms(tmp_path, [name], is_windows=True)
        assert [(m.name, m.form) for m in got] == [(name, form)]


def test_complete_family_reports_nothing(tmp_path):
    for f in ("", ".cmd", ".exe"):
        (tmp_path / f"machine-local{f}").write_text("x")
    assert rf.missing_forms(tmp_path, ["machine-local"], is_windows=True) == []


def test_posix_checks_bare_only(tmp_path):
    got = rf.missing_forms(tmp_path, ["machine-local"], is_windows=False)
    assert [(m.name, m.form) for m in got] == [("machine-local", "")]
    (tmp_path / "machine-local").write_text("x")
    assert rf.missing_forms(tmp_path, ["machine-local"], is_windows=False) == []


def test_exec_shaped_name_requires_no_exe():
    assert rf.required_forms_for("claude-author", True) == ("", ".cmd")
    assert rf.required_forms_for("machine-local", True) == ("", ".cmd", ".exe")
    assert rf.required_forms_for("claude-author", False) == ("",)
    assert rf.required_forms_for("machine-local", False) == ("",)


def test_exec_shaped_name_missing_forms_omits_exe(tmp_path):
    got = rf.missing_forms(tmp_path, ["claude-author"], is_windows=True)
    assert [m.form for m in got] == ["", ".cmd"]


def test_platform_localize_has_no_bare_requirement(tmp_path):
    got = rf.missing_forms(tmp_path, ["platform-localize"], is_windows=True)
    assert [m.form for m in got] == [".cmd", ".exe"]
    assert rf.missing_forms(tmp_path, ["platform-localize"], is_windows=False) == []


def test_missing_form_is_frozen(tmp_path):
    m = rf.missing_forms(tmp_path, ["machine-local"], is_windows=False)[0]
    try:
        m.name = "other"  # type: ignore[misc]
    except Exception:
        return
    raise AssertionError("MissingForm must be frozen")


def test_remedy_command_with_engine_root():
    root = Path("/eng/root")
    assert rf.remedy_command(root) == (
        f"{sys.executable} -m coordinator_core.install.substrate --engine-root {root}"
    )


def test_remedy_command_quotes_a_spaced_engine_root():
    out = rf.remedy_command(Path("/eng/my root"))
    assert out.endswith('--engine-root "/eng/my root"')


def test_remedy_command_without_engine_root():
    out = rf.remedy_command(None)
    assert "--engine-root <path-to-engine-root>" in out
    assert "unresolved" in out


def test_reserved_names_come_from_substrate():
    names = rf.reserved_names()
    assert {"machine-local", "resolve-coordinator-clone", "platform-localize"} <= names


def test_reserved_names_equal_substrate_constant():
    from coordinator_core.install import substrate

    assert rf.reserved_names() == frozenset(substrate._AGENT_HELPER_RESERVED_NAMES)
    assert "claude-home" in rf.reserved_names()
    assert ("claude-author" in rf.reserved_names()) == (__import__("os").name == "nt")


def test_reserved_names_nt_set_adds_claude_author(monkeypatch):
    from coordinator_core.install import substrate

    monkeypatch.setattr(
        substrate,
        "_AGENT_HELPER_RESERVED_NAMES",
        frozenset({"machine-local", "claude-author", "claude-home"}),
    )
    assert "claude-author" in rf.reserved_names()
    got = rf.missing_forms(Path("/nonexistent-bin"), ["claude-author"], is_windows=True)
    assert [m.form for m in got] == ["", ".cmd"]


def test_remedy_command_flag_is_accepted_by_substrate_cli():
    import re

    src = (Path(rf.__file__).parent / "substrate.py").read_text(encoding="utf-8")
    assert re.search(r'add_argument\(\s*"--engine-root"', src)
    assert rf.remedy_command(Path("/x")).split()[1:3] == ["-m", "coordinator_core.install.substrate"]


def test_expected_names_without_engine_root_is_every_name():
    assert rf.expected_names(None, ["a", "b"]) == frozenset({"a", "b"})


def test_expected_names_drops_a_name_the_engine_does_not_serve(tmp_path, monkeypatch):
    from coordinator_core.install import door_install
    from coordinator_core.warm import engine_root as er

    monkeypatch.setattr(er, "is_engine_root", lambda p: True)
    monkeypatch.setattr(
        door_install, "engine_carries_entrypoint_script", lambda root, n: n == "served"
    )
    assert rf.expected_names(tmp_path, ["served", "retired"]) == frozenset({"served"})
    for f in ("", ".cmd", ".exe"):
        (tmp_path / f"served{f}").write_text("x")
    names = rf.expected_names(tmp_path, ["served", "retired"])
    assert rf.missing_forms(tmp_path, names, is_windows=True) == []
    assert rf.missing_forms(tmp_path, ["served", "retired"], is_windows=True) != []


def test_expected_names_unstamped_engine_root_narrows_nothing(tmp_path):
    assert rf.expected_names(tmp_path, ["a"]) == frozenset({"a"})
