"""A --dest-root round builds the door against the dest root, with the configured mirror absent.

Run: python -m pytest coordinator/bin/tests/test_publish_dest_root_door_rebuild.py -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_dest_root_door_rebuild_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

STAMP = "sha:abc"


def _install_fake_rebuild(monkeypatch, seen):
    from coordinator_core.install import door_install

    def fake(union_root, engine_root, **kwargs):
        engine_root = Path(engine_root)
        seen.append(engine_root)
        if not (engine_root / "coordinator_core" / "_engine_stamp").is_file():
            raise door_install.MirrorDoorRebuildError(
                f"{engine_root} carries no coordinator_core/_engine_stamp -- not a published engine root"
            )
        for rel in publish._DOOR_IMAGE_RELS:
            image = f"image {rel}".encode()
            (union_root / rel).parent.mkdir(parents=True, exist_ok=True)
            (union_root / rel).write_bytes(image)
            record = {"engine_stamp": kwargs["engine_stamp"], "image_sha256": hashlib.sha256(image).hexdigest(),
                      "sources": {}}
            (union_root / f"{rel}.provenance.json").write_text(json.dumps(record))
        return True

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", fake)
    monkeypatch.setattr(publish, "_seed_union_from_head", lambda *a, **k: None)


def test_absent_mirror_round_builds_against_the_dest_root_and_writes_the_prebuilt(monkeypatch, tmp_path):
    live, clone = tmp_path / "live", tmp_path / "clone"
    (clone / "coordinator_core").mkdir(parents=True)
    (clone / "coordinator_core" / "_engine_stamp").write_text(STAMP)
    assert not live.exists()
    seen: list = []
    _install_fake_rebuild(monkeypatch, seen)
    monkeypatch.setattr(publish, "_DEST_ROOT_OVERRIDE", publish.DestRootOverride.of(live, clone))
    monkeypatch.setattr(publish, "_DOOR_PREBUILT_OUT", tmp_path / "out")
    ok, _files, _held = publish._rebuild_round_door(clone, tmp_path / "u", warm=False, engine_stamp=STAMP)
    assert ok
    assert seen == [clone]
    assert (tmp_path / "out" / "door-prebuilt.json").is_file()
    assert not live.exists()


def test_without_an_override_the_engine_root_is_the_repo_root(monkeypatch, tmp_path):
    mirror = tmp_path / "mirror"
    (mirror / "coordinator_core").mkdir(parents=True)
    (mirror / "coordinator_core" / "_engine_stamp").write_text(STAMP)
    seen: list = []
    _install_fake_rebuild(monkeypatch, seen)
    monkeypatch.setattr(publish, "_DEST_ROOT_OVERRIDE", None)
    monkeypatch.setattr(publish, "_DOOR_PREBUILT_OUT", tmp_path / "out")
    ok, *_ = publish._rebuild_round_door(mirror, tmp_path / "u", warm=False, engine_stamp=STAMP)
    assert ok
    assert seen == [mirror]
    assert (tmp_path / "out" / "door-prebuilt.json").is_file()
