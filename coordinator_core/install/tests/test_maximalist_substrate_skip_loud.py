"""The maximalist call site names a skipped resolver family loudly, with the runnable remedy."""
from __future__ import annotations

from coordinator_core.install import maximalist, resolver_family


def test_skip_line_names_cause_and_remedy():
    line = maximalist.resolver_family_skip_line("engine root unresolved", None)
    assert line.startswith("install-substrate did not install the resolver family: engine root unresolved; remedy: ")
    assert resolver_family.remedy_command(None) in line


def test_gap_cause_none_when_family_complete(tmp_path):
    for name in resolver_family.reserved_names():
        for form in resolver_family.required_forms_for(name, False):
            (tmp_path / f"{name}{form}").write_text("x")
    assert maximalist.resolver_family_gap_cause(tmp_path, is_windows=False) is None


def test_gap_cause_names_missing_members(tmp_path):
    cause = maximalist.resolver_family_gap_cause(tmp_path, is_windows=True)
    assert cause is not None
    assert "machine-local.exe" in cause and "machine-local.cmd" in cause
    assert str(tmp_path) in cause


def test_announce_prints_named_line_to_stderr(capsys, monkeypatch):
    monkeypatch.setattr(
        "coordinator_core.engine_root.coordinator_engine_root_with_class", lambda: (None, "unresolved")
    )
    maximalist._announce_resolver_family_skip("tracked file absent")
    err = capsys.readouterr().err
    assert "install-substrate did not install the resolver family: tracked file absent; remedy: " in err
    assert "engine root unresolved" in err
