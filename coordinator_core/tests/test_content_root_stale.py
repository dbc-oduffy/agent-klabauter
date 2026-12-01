"""Behaviour of content_root_stale.stale_findings against a real machine-local registry."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import content_root_stale as cs
from coordinator_core.machine_resolver import _registry_get_exact

OLD = "doe" + "_claude"
OLD_ENV = "REPO_" + OLD.upper()


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = tmp_path / "machine-local"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv(OLD_ENV, raising=False)

    def write(body: str) -> None:
        (reg / "registry.toml").write_text(body, encoding="utf-8")

    return write


def test_old_repos_key_only_reports_set_command(registry):
    registry(f'[repos]\n{OLD} = "/x/content"\n')
    found = cs.stale_findings({}, _registry_get_exact)
    assert [f.fix for f in found] == ['machine-local set repos.content_root "/x/content"']


def test_old_engine_key_only_reports_set_command(registry):
    registry(f'[engine.working_repos]\n{OLD} = "/x/eng"\n')
    found = cs.stale_findings({}, _registry_get_exact)
    assert [f.fix for f in found] == [
        'machine-local set engine.working_repos.content_root "/x/eng"'
    ]


def test_new_keys_stored_reports_nothing(registry):
    registry(
        f'[repos]\ncontent_root = "/n"\n{OLD} = "/x"\n'
        f'[engine.working_repos]\ncontent_root = "/n"\n{OLD} = "/x"\n'
    )
    assert cs.stale_findings({}, _registry_get_exact) == []


def test_nothing_stored_reports_nothing(registry):
    registry("")
    assert cs.stale_findings({}, _registry_get_exact) == []


def test_old_env_var_reports_unset_and_value_never_used(registry):
    registry("")
    found = cs.stale_findings({OLD_ENV: "/never/used"}, _registry_get_exact)
    assert len(found) == 1
    assert found[0].kind == "env-var"
    assert f"unset {OLD_ENV}" in found[0].fix
    assert f"Remove-Item Env:{OLD_ENV}" in found[0].fix
    assert "/never/used" not in cs.render(found)


def test_empty_env_var_is_not_reported(registry):
    registry("")
    assert cs.stale_findings({OLD_ENV: ""}, _registry_get_exact) == []


def test_value_with_quote_is_escaped(registry):
    registry(f'[repos]\n{OLD} = "/x/a\\"b"\n')
    found = cs.stale_findings({}, _registry_get_exact)
    assert found[0].fix == 'machine-local set repos.content_root "/x/a\\"b"'
