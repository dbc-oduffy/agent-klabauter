"""host_install_muse: named keys merged into settings.json, other keys kept, idempotent, lock-gated, verified."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install import host_install_muse as him
from coordinator_core.install.host_install_grok import _try_lock


@pytest.fixture(autouse=True)
def _mutation_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"PATH": str(tmp_path / "emptybin"), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    env.update(extra)
    return env


def _file(tmp_path: Path) -> Path:
    return tmp_path / ".config" / "muse" / "settings.json"


def _seed(tmp_path: Path, doc: dict) -> bytes:
    _file(tmp_path).parent.mkdir(parents=True)
    raw = (json.dumps(doc, indent=2) + "\n").encode()
    _file(tmp_path).write_bytes(raw)
    return raw


def test_fresh_home_writes_every_required_key(tmp_path: Path) -> None:
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    assert r.config_path == _file(tmp_path)
    doc = json.loads(_file(tmp_path).read_text())
    assert doc["schema_version"] == 1
    assert doc["contributor_mode_enabled"] is False
    assert doc["permissions"] == {"schema_version": 1, "default_profile": ":unrestricted"}
    assert doc["local_session_messaging"]["enabled"] is True
    assert doc["run"] == {"workflow_trigger_mode": "auto", "subagent_delegation_mode": "auto"}
    assert doc["reasoning_effort"] == "high"
    assert doc["model_reasoning_efforts"]["muse-wonder-1.0"] == "medium"
    assert not (_file(tmp_path).parent / him.LOCK_FILE).exists()
    assert him.verify(tmp_path, _env(tmp_path)) == []


def test_existing_tui_and_tools_keys_survive_in_order(tmp_path: Path) -> None:
    seed = {
        "schema_version": 1,
        "model_reasoning_efforts": {"muse-wonder-1.0": "low", "other-model": "max"},
        "tui": {"verbose_output": "less"},
        "contributor_mode_enabled": True,
        "tools": {"web_search": {"mode": "hosted"}},
    }
    _seed(tmp_path, seed)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_WRITTEN
    doc = json.loads(_file(tmp_path).read_text())
    assert doc["tui"] == seed["tui"]
    assert doc["tools"] == seed["tools"]
    assert doc["model_reasoning_efforts"] == {"muse-wonder-1.0": "medium", "other-model": "max"}
    assert doc["contributor_mode_enabled"] is False
    assert list(doc)[:5] == list(seed)


def test_second_run_reports_current_and_leaves_bytes_identical(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    first = _file(tmp_path).read_bytes()
    mtime = _file(tmp_path).stat().st_mtime_ns
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == first
    assert _file(tmp_path).stat().st_mtime_ns == mtime


def test_already_satisfied_file_is_not_reformatted(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    odd = json.dumps(doc, indent=4).encode()
    _file(tmp_path).write_bytes(odd)
    assert him.apply(tmp_path, _env(tmp_path)).mcp == him.MCP_CURRENT
    assert _file(tmp_path).read_bytes() == odd


@pytest.mark.parametrize("raw", [b"{not json", b"[1, 2]", b"\xff\xfe"])
def test_malformed_file_is_refused_and_left_byte_identical(tmp_path: Path, raw: bytes) -> None:
    _file(tmp_path).parent.mkdir(parents=True)
    _file(tmp_path).write_bytes(raw)
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert r.notes
    assert _file(tmp_path).read_bytes() == raw
    assert him.verify(tmp_path, _env(tmp_path))


def test_non_object_parent_is_refused_and_left_byte_identical(tmp_path: Path) -> None:
    raw = _seed(tmp_path, {"run": "legacy-string"})
    r = him.apply(tmp_path, _env(tmp_path))
    assert r.mcp == him.MCP_MALFORMED
    assert _file(tmp_path).read_bytes() == raw


def test_verify_lists_a_wrong_key_by_path(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    doc = json.loads(_file(tmp_path).read_text())
    doc["permissions"]["default_profile"] = ":default"
    del doc["run"]["subagent_delegation_mode"]
    doc["contributor_mode_enabled"] = 0
    _file(tmp_path).write_text(json.dumps(doc))
    assert him.verify(tmp_path, _env(tmp_path)) == [
        "contributor_mode_enabled",
        "permissions.default_profile",
        "run.subagent_delegation_mode",
    ]


def test_verify_on_a_missing_file_lists_every_key(tmp_path: Path) -> None:
    assert him.verify(tmp_path, _env(tmp_path)) == [him.dotted(k) for k, _ in him.REQUIRED]


def test_check_writes_nothing(tmp_path: Path) -> None:
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_WOULD_WRITE
    assert not _file(tmp_path).exists()
    raw = _seed(tmp_path, {"tui": {}})
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_WOULD_WRITE
    assert _file(tmp_path).read_bytes() == raw


def test_check_on_a_satisfied_file_reports_current(tmp_path: Path) -> None:
    him.apply(tmp_path, _env(tmp_path))
    assert him.apply(tmp_path, _env(tmp_path), check=True).mcp == him.MCP_CURRENT


def test_xdg_config_home_overrides_the_default_dir(tmp_path: Path) -> None:
    # external-constraint: muse 1.4.25 reads $XDG_CONFIG_HOME/muse (host_registry's muse spec), not $MUSE_HOME.
    xdg = tmp_path / "xdg"
    r = him.apply(tmp_path, _env(tmp_path, XDG_CONFIG_HOME=str(xdg)))
    assert r.config_path == xdg / "muse" / "settings.json"
    assert (xdg / "muse" / "settings.json").exists()
    assert not _file(tmp_path).exists()


def test_held_lock_skips_and_writes_nothing(tmp_path: Path) -> None:
    import os

    _file(tmp_path).parent.mkdir(parents=True)
    lock = _file(tmp_path).parent / him.LOCK_FILE
    fd = os.open(lock, os.O_CREAT | os.O_RDWR)
    try:
        assert _try_lock(fd)
        r = him.apply(tmp_path, _env(tmp_path))
    finally:
        os.close(fd)
    assert r.mcp == him.MCP_SKIPPED
    assert not _file(tmp_path).exists()
    assert lock.exists()


def test_machine_mutation_switch_refuses_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(him.HostInstallRefused):
        him.apply(tmp_path, _env(tmp_path))
    assert not _file(tmp_path).exists()
