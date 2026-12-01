"""The publish mirror reverse lookup resolves a `${key}` registry path the way registry_get does."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent.parent
_KEY = "some-engine-mirror"


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_mirror_key_keyref_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def test_mirror_key_resolves_a_key_reference_path(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    reg = tmp_path / "registry"
    reg.mkdir()
    (reg / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    (reg / "registry.local.toml").write_text(
        f'[repos]\nengine = "{live.as_posix()}"\n[publish.mirrors]\n"{_KEY}.path" = "${{repos.engine}}"\n',
        encoding="utf-8",
    )
    for name in list(os.environ):
        if name.startswith("MACHINE_LOCAL_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))

    assert publish._publish_mirror_key_for_repo_root(live) == _KEY
    assert publish._publish_mirror_key_for_repo_root(tmp_path / "elsewhere") is None
