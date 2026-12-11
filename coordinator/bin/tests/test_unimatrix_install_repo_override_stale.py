"""The pre-rename content-root env var is a retired, reported-only name: the installer neither emits nor honours it."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.content_root_stale import render, stale_findings

INSTALLER = Path(__file__).resolve().parent.parent / "unimatrix-install.py"
OLD_ENV = "REPO_" + ("doe" + "_claude").upper()


def _no_keys(_key):
    return None


def test_installer_source_neither_reads_nor_prints_the_retired_env_var():
    text = INSTALLER.read_text(encoding="utf-8")
    assert OLD_ENV not in text
    assert "env var is ignored" not in text


def test_set_env_var_with_no_registry_key_is_reported_with_an_unset_fix_not_honoured():
    findings = stale_findings({OLD_ENV: "/somewhere"}, _no_keys)
    assert [f.kind for f in findings] == ["env-var"]
    line = render(findings)
    assert line.startswith(f"{OLD_ENV} is ignored; fix: unset {OLD_ENV}")
    assert "/somewhere" not in line


def test_clean_environment_reports_nothing():
    assert stale_findings({}, _no_keys) == []
