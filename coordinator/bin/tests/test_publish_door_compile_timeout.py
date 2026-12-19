"""A door compile timeout during publish retries, or reuses HEAD's door when its sources are unchanged.

Run: python -m pytest coordinator/bin/tests/test_publish_door_compile_timeout.py -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_door_compile_timeout_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()

from coordinator_core.install import door_install  # noqa: E402

STAMP = "sha:abc"
DOOR_DIR = publish._DOOR_DIR_REL
SOURCE_RELS = [rel for rel in publish._DOOR_INPUT_RELS if not rel.endswith(".py")]
TIMEOUT_TEXT = "door build: compile timed out after 120s\ncommand: clang -O2 door_generated.c"

FAKE_BUILD_PY = '''
import json
from pathlib import Path

_PROVENANCE_SUFFIX = ".provenance.json"
_HERE = Path(__file__).resolve().parent
SOURCES = [_HERE / "door.c"]


def build(engine_root, python_bin=None, compiler=None, output=None, **kwargs):
    counter = _HERE / "attempts.txt"
    attempts = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(attempts + 1))
    fail_until = int((_HERE / "fail_until.txt").read_text())
    if attempts < fail_until:
        raise SystemExit(%(message)r)
    output.write_bytes(b"fresh door")
    record = {"sources": {"door.c": __import__("hashlib").sha256((_HERE / "door.c").read_bytes()).hexdigest()}}
    Path(str(output) + _PROVENANCE_SUFFIX).write_text(json.dumps(record))
'''


def _sha(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r", b"")).hexdigest()


def _make_union(tmp_path: Path, *, fail_until: int, message: str = TIMEOUT_TEXT) -> Path:
    union = tmp_path / "union"
    door_dir = union / DOOR_DIR
    door_dir.mkdir(parents=True)
    (door_dir / "door.c").write_bytes(b"int main(void){return 0;}\n")
    (door_dir / "build.py").write_text(FAKE_BUILD_PY % {"message": message})
    (door_dir / "fail_until.txt").write_text(str(fail_until))
    return union


def _attempts(union: Path) -> int:
    counter = union / DOOR_DIR / "attempts.txt"
    return int(counter.read_text()) if counter.exists() else 0


@pytest.fixture
def win32(monkeypatch):
    monkeypatch.setattr(door_install, "sys", types.SimpleNamespace(platform="win32"))


def test_one_timeout_then_success_rebuilds_without_fatal(win32, tmp_path, capsys):
    union = _make_union(tmp_path, fail_until=1)
    ok, files, held = publish._rebuild_round_door(tmp_path / "repo", union, warm=False)
    assert ok
    assert _attempts(union) == 2
    assert (union / DOOR_DIR / "door.exe").read_bytes() == b"fresh door"
    assert files and not held
    assert "FATAL" not in capsys.readouterr().err


def test_a_non_timeout_failure_is_not_retried_and_fatals(win32, tmp_path, capsys):
    union = _make_union(tmp_path, fail_until=5, message="door build: clang exited 1")
    ok, files, _held = publish._rebuild_round_door(tmp_path / "repo", union, warm=False)
    assert not ok and files == {}
    assert _attempts(union) == 1
    assert "FATAL — door rebuild" in capsys.readouterr().err


def _head_door(sources: "dict[str, bytes]", *, recorded: "dict[str, bytes] | None" = None) -> "dict[str, bytes]":
    """HEAD's door pair, its provenance recording `recorded` (default: `sources`) hashes."""
    recorded = sources if recorded is None else recorded
    blobs: "dict[str, bytes]" = {}
    for image_rel in publish._DOOR_IMAGE_RELS:
        image = f"image {image_rel}".encode()
        blobs[image_rel] = image
        record = {
            "engine_stamp": STAMP,
            "image_sha256": hashlib.sha256(image).hexdigest(),
            "sources": {Path(rel).name: _sha(data) for rel, data in recorded.items()},
        }
        blobs[f"{image_rel}.provenance.json"] = json.dumps(record).encode()
    return blobs


def _timeout_round(monkeypatch, tmp_path, head_sources, *, recorded=None, engine_stamp=STAMP):
    union = tmp_path / "union"
    for rel, data in head_sources.items():
        (union / rel).parent.mkdir(parents=True, exist_ok=True)
        (union / rel).write_bytes(data)
    head = _head_door(head_sources, recorded=recorded)

    def timing_out(*_a, **_k):
        raise door_install.MirrorDoorCompileTimeout("door rebuild failed after 2 timed-out compiles")

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", timing_out)
    monkeypatch.setattr(publish, "_head_blob_bytes", lambda _root, rel: head.get(rel))
    return publish._rebuild_round_door(tmp_path / "repo", union, warm=True, engine_stamp=engine_stamp), union


SOURCES = {rel: f"source {rel}\n".encode() for rel in SOURCE_RELS}


def test_persistent_timeout_with_unchanged_sources_reuses_head_door(monkeypatch, tmp_path, capsys):
    (ok, files, held), union = _timeout_round(monkeypatch, tmp_path, SOURCES)
    assert ok and not held
    assert set(files) == set(publish._DOOR_ARTIFACT_RELS)
    assert all(path.is_file() for path in files.values())
    err = capsys.readouterr().err
    assert "FATAL" not in err
    assert "reusing HEAD's door" in err


def test_persistent_timeout_with_drifted_sources_still_fatals(monkeypatch, tmp_path, capsys):
    stale = {rel: b"older source\n" for rel in SOURCES}
    (ok, files, _held), _union = _timeout_round(monkeypatch, tmp_path, SOURCES, recorded=stale)
    assert not ok and files == {}
    assert "FATAL — door rebuild" in capsys.readouterr().err


def test_persistent_timeout_with_a_stamp_the_head_door_does_not_attest_still_fatals(monkeypatch, tmp_path, capsys):
    (ok, files, _held), _union = _timeout_round(monkeypatch, tmp_path, SOURCES, engine_stamp="sha:other")
    assert not ok and files == {}
    assert "FATAL — door rebuild" in capsys.readouterr().err


def test_persistent_timeout_with_no_head_door_still_fatals(monkeypatch, tmp_path, capsys):
    union = tmp_path / "union"
    for rel, data in SOURCES.items():
        (union / rel).parent.mkdir(parents=True, exist_ok=True)
        (union / rel).write_bytes(data)

    def timing_out(*_a, **_k):
        raise door_install.MirrorDoorCompileTimeout("timed out")

    monkeypatch.setattr(door_install, "rebuild_door_for_mirror", timing_out)
    monkeypatch.setattr(publish, "_head_blob_bytes", lambda _root, _rel: None)
    ok, files, _held = publish._rebuild_round_door(tmp_path / "repo", union, warm=True, engine_stamp=STAMP)
    assert not ok and files == {}
    assert "FATAL — door rebuild" in capsys.readouterr().err


def test_two_timed_out_compiles_raise_the_timeout_subclass(win32, tmp_path):
    union = _make_union(tmp_path, fail_until=99)
    with pytest.raises(door_install.MirrorDoorCompileTimeout):
        door_install.rebuild_door_for_mirror(union, tmp_path / "repo")
    assert _attempts(union) == door_install.MIRROR_DOOR_COMPILE_ATTEMPTS
