"""The breadcrumb writer hook never writes a root `judge_plugin_root` distrusts, and never touches an existing breadcrumb for it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.hooks import session_start_write_plugin_root_breadcrumb as hook

pytestmark = pytest.mark.complete


def _registry(home: Path, version: str, install_path: Path) -> None:
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@agent-coordinator": [{"version": version, "installPath": str(install_path)}]}}),
        encoding="utf-8",
    )


def _cache(home: Path, version: str) -> Path:
    path = home / ".claude" / "plugins" / "cache" / "agent-coordinator" / "coordinator" / version
    path.mkdir(parents=True, exist_ok=True)
    return path


def _env(monkeypatch: pytest.MonkeyPatch, home: Path, root: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))


def test_stale_cache_root_leaves_existing_breadcrumb_byte_identical(monkeypatch, tmp_path: Path) -> None:
    new = _cache(tmp_path, "0.1.13")
    old = _cache(tmp_path, "0.1.10")
    _registry(tmp_path, "0.1.13", new)
    breadcrumb = tmp_path / ".claude" / ".coordinator-plugin-root"
    original = b"C:/some/other/root\r\n"
    breadcrumb.write_bytes(original)
    _env(monkeypatch, tmp_path, old)
    hook._handler({})
    assert breadcrumb.read_bytes() == original


def test_stale_cache_root_creates_no_breadcrumb(monkeypatch, tmp_path: Path) -> None:
    new = _cache(tmp_path, "0.1.13")
    old = _cache(tmp_path, "0.1.10")
    _registry(tmp_path, "0.1.13", new)
    _env(monkeypatch, tmp_path, old)
    hook._handler({})
    assert not (tmp_path / ".claude" / ".coordinator-plugin-root").exists()


def test_cache_equal_to_registry_is_written(monkeypatch, tmp_path: Path) -> None:
    new = _cache(tmp_path, "0.1.13")
    _registry(tmp_path, "0.1.13", new)
    _env(monkeypatch, tmp_path, new)
    hook._handler({})
    assert (tmp_path / ".claude" / ".coordinator-plugin-root").read_text(encoding="utf-8").strip() == new.as_posix()


def test_non_cache_checkout_root_is_written(monkeypatch, tmp_path: Path) -> None:
    new = _cache(tmp_path, "0.1.13")
    _registry(tmp_path, "0.1.13", new)
    checkout = tmp_path / "checkout" / "coordinator"
    checkout.mkdir(parents=True)
    _env(monkeypatch, tmp_path, checkout)
    hook._handler({})
    assert (tmp_path / ".claude" / ".coordinator-plugin-root").read_text(encoding="utf-8").strip() == checkout.as_posix()


def test_writer_opens_file_with_lf_newline(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    _env(monkeypatch, tmp_path, root)
    calls: list[tuple[tuple, dict]] = []
    real = os.fdopen

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(hook.os, "fdopen", spy)
    hook._handler({})
    assert len(calls) == 1
    args, kwargs = calls[0]
    newline = kwargs.get("newline", args[5] if len(args) > 5 else None)
    assert newline == "\n"
    assert (tmp_path / ".claude" / ".coordinator-plugin-root").read_bytes() == root.as_posix().encode() + b"\n"
