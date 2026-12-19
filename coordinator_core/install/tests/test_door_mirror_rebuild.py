"""rebuild_door_for_mirror: the publish mirror's door is rebuilt from the
mirror's own transformed sources, and a missing compiler fails loudly."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install
from coordinator_core.warm.door import build as real_build

_STUB_BUILD = r'''
import hashlib, json
from pathlib import Path

_DIR = Path(__file__).resolve().parent
SOURCES = tuple(_DIR / n for n in ("door.c", "door_core.c", "door_core.h", "door_env_set.h"))
_PROVENANCE_SUFFIX = ".provenance.json"

def source_sha256(path):
    return hashlib.sha256(path.read_bytes().replace(bytes([13]), b"")).hexdigest()

def build(engine_root, *, python_bin=None, compiler=None, output=None):
    Path(output).write_bytes(b"MZ-rebuilt")
    (Path(output).parent / (Path(output).name + _PROVENANCE_SUFFIX)).write_text(
        json.dumps({"sources": {p.name: source_sha256(p) for p in SOURCES}}))
    (_DIR / "call.json").write_text(json.dumps(
        {"engine_root": str(engine_root), "output": str(output)}))
    return output
'''


def _mirror(tmp_path: Path, build_source: str) -> Path:
    door_dir = tmp_path / "mirror" / "coordinator_core" / "warm" / "door"
    door_dir.mkdir(parents=True)
    for name in ("door.c", "door_core.c", "door_core.h", "door_env_set.h"):
        (door_dir / name).write_text(f"// transformed {name} CONTENT_ROOT\n", encoding="utf-8")
    (door_dir / "door.exe").write_bytes(b"MZ-stale")
    (door_dir / "build.py").write_text(build_source, encoding="utf-8")
    return tmp_path / "mirror"


@pytest.fixture(autouse=True)
def _windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")


def test_rebuild_compiles_the_mirrors_sources_and_bakes_the_published_root(tmp_path):
    mirror = _mirror(tmp_path, _STUB_BUILD)
    published_root = tmp_path / "klabauter"

    assert door_install.rebuild_door_for_mirror(mirror, published_root) is True

    door_dir = mirror / "coordinator_core" / "warm" / "door"
    call = json.loads((door_dir / "call.json").read_text())
    assert call["engine_root"] == str(published_root)
    assert Path(call["output"]).parent != door_dir
    assert (door_dir / "door.exe").read_bytes() == b"MZ-rebuilt"
    assert (door_dir / "door.exe.provenance.json").exists()
    assert not (door_dir / "door.engine-root.txt").exists()


def test_missing_compiler_fails_the_round_naming_the_cause(tmp_path, monkeypatch):
    mirror = _mirror(tmp_path, Path(real_build.__file__).read_text(encoding="utf-8"))
    engine_root = tmp_path / "klabauter"
    (engine_root / "coordinator_core").mkdir(parents=True)
    (engine_root / "coordinator_core" / "_engine_stamp").write_text("x")
    monkeypatch.setenv("PATH", "")

    with pytest.raises(door_install.MirrorDoorRebuildError, match="no C compiler found"):
        door_install.rebuild_door_for_mirror(mirror, engine_root)

    door_dir = mirror / "coordinator_core" / "warm" / "door"
    assert (door_dir / "door.exe").read_bytes() == b"MZ-stale"


_STAMP_AWARE_BUILD = _STUB_BUILD.replace(
    "def build(engine_root, *, python_bin=None, compiler=None, output=None):",
    "def build(engine_root, *, python_bin=None, compiler=None, output=None, engine_stamp=None):",
).replace(
    '{"engine_root": str(engine_root), "output": str(output)}',
    '{"engine_root": str(engine_root), "output": str(output), "engine_stamp": engine_stamp}',
)


def test_engine_stamp_override_reaches_the_mirror_build(tmp_path):
    mirror = _mirror(tmp_path, _STAMP_AWARE_BUILD)

    assert door_install.rebuild_door_for_mirror(mirror, tmp_path / "k", engine_stamp="sha:X") is True

    call = json.loads((mirror / "coordinator_core/warm/door/call.json").read_text())
    assert call["engine_stamp"] == "sha:X"


def test_absent_keyword_leaves_the_build_call_unchanged(tmp_path):
    mirror = _mirror(tmp_path, _STAMP_AWARE_BUILD)

    assert door_install.rebuild_door_for_mirror(mirror, tmp_path / "k") is True

    call = json.loads((mirror / "coordinator_core/warm/door/call.json").read_text())
    assert call["engine_stamp"] is None


def test_mirror_predating_the_keyword_fails_naming_the_gap(tmp_path):
    mirror = _mirror(tmp_path, _STUB_BUILD)

    with pytest.raises(door_install.MirrorDoorRebuildError, match="predates the engine_stamp"):
        door_install.rebuild_door_for_mirror(mirror, tmp_path / "k", engine_stamp="sha:X")

    assert (mirror / "coordinator_core/warm/door/door.exe").read_bytes() == b"MZ-stale"


def _engine_root_with_stamp(tmp_path: Path, stamp: str) -> Path:
    root = tmp_path / "dest"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text(f"{stamp}\n")
    return root


def test_windows_provenance_records_override_over_destination_stamp(tmp_path, monkeypatch):
    monkeypatch.setattr(real_build, "_compiler_version", lambda kind, path: "v")
    exe = tmp_path / "door.exe"
    exe.write_bytes(b"MZ")
    root = _engine_root_with_stamp(tmp_path, "sha:live")

    real_build.write_provenance(exe, "gcc", "cc", root, engine_stamp="sha:X")
    assert json.loads((tmp_path / "door.exe.provenance.json").read_text())["engine_stamp"] == "sha:X"

    real_build.write_provenance(exe, "gcc", "cc", root)
    assert json.loads((tmp_path / "door.exe.provenance.json").read_text())["engine_stamp"] == "sha:live"


def test_posix_provenance_records_override_over_destination_stamp(tmp_path, monkeypatch):
    from coordinator_core.warm.door import build_posix

    monkeypatch.setattr(build_posix, "_compiler_version", lambda path: "v")
    exe = tmp_path / "door"
    exe.write_bytes(b"ELF")
    root = _engine_root_with_stamp(tmp_path, "sha:live")

    build_posix.write_provenance(exe, "cc", root, engine_stamp="sha:X")
    assert json.loads((tmp_path / "door.provenance.json").read_text())["engine_stamp"] == "sha:X"

    build_posix.write_provenance(exe, "cc", root)
    assert json.loads((tmp_path / "door.provenance.json").read_text())["engine_stamp"] == "sha:live"


_RESTAMP_BUILD = r'''
import hashlib
from pathlib import Path

_DIR = Path(__file__).resolve().parent
_SOURCE = _DIR / "door.c"
SOURCES = tuple(_DIR / n for n in ("door.c", "door_core.c", "door_core.h", "door_env_set.h"))
_PROVENANCE_SUFFIX = ".provenance.json"

def source_sha256(path):
    return hashlib.sha256(path.read_bytes().replace(bytes([13]), b"")).hexdigest()

def portable_python_bin(p):
    return "py:" + str(p)

def _find_compiler(requested):
    if requested == "missing":
        raise SystemExit("door build: no C compiler found on PATH")
    return "clang", "/usr/bin/clang"

def _compiler_version(kind, path):
    return "clang version 1"

def _render(source, engine_root=None):
    return source

def _portable_flag(flag):
    return flag.replace(str(_DIR), "<door_dir>")

def _compile_flags(kind, windowless=False):
    return ["-O2", str(_DIR) + "/x"] + (["-DDOOR_WINDOWLESS"] if windowless else [])
'''

_ENGINE_STAMP_OLD = "sha:old"
_ENGINE_STAMP_NEW = "sha:new"


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _restamp_mirror(tmp_path: Path) -> tuple[Path, Path]:
    """A mirror whose committed images and provenance match what the fake
    build module would record now, stamped `sha:old`."""
    mirror = _mirror(tmp_path, _RESTAMP_BUILD)
    door_dir = mirror / "coordinator_core" / "warm" / "door"
    ns: dict = {"__file__": str(door_dir / "build.py")}
    exec((door_dir / "build.py").read_text(encoding="utf-8"), ns)
    rendered = (door_dir / "door.c").read_text(encoding="utf-8")
    for name, gui in (("door.exe", False), ("door-w.exe", True)):
        image = f"MZ-{name}".encode()
        (door_dir / name).write_bytes(image)
        record = {
            "engine_stamp": _ENGINE_STAMP_OLD,
            "require_warm": False,
            "python_bin": "py:" + str(Path(sys.executable)),
            "rendered_source_sha256": _sha(rendered.encode("utf-8")),
            "compile_flags": [ns["_portable_flag"](f) for f in ns["_compile_flags"]("clang", gui)],
            "door_c_sha256": ns["source_sha256"](door_dir / "door.c"),
            "sources": {p.name: ns["source_sha256"](p) for p in ns["SOURCES"]},
            "image_sha256": _sha(image),
            "compiler": "clang",
            "compiler_version": "clang version 1",
            "built_at": "2026-01-01T00:00:00+00:00",
            "git_commit": "abc",
        }
        (door_dir / f"{name}.provenance.json").write_text(json.dumps(record), encoding="utf-8")
    engine_root = tmp_path / "dest"
    (engine_root / "coordinator_core").mkdir(parents=True)
    (engine_root / "coordinator_core" / "_engine_stamp").write_text("sha:new\n")
    return mirror, engine_root


def _prov(mirror: Path, name: str) -> dict:
    return json.loads((mirror / "coordinator_core/warm/door" / f"{name}.provenance.json").read_text())


def _restamp(mirror: Path, engine_root: Path, **kw) -> bool:
    return door_install.restamp_mirror_door(
        mirror, engine_root, engine_stamp=_ENGINE_STAMP_NEW,
        python_bin=Path(sys.executable), **kw,
    )


def test_restamp_rewrites_only_the_engine_stamp_in_both_images(tmp_path):
    mirror, engine_root = _restamp_mirror(tmp_path)
    before = {n: _prov(mirror, n) for n in ("door.exe", "door-w.exe")}

    assert _restamp(mirror, engine_root) is True

    for name, old in before.items():
        new = _prov(mirror, name)
        assert new.pop("engine_stamp") == _ENGINE_STAMP_NEW
        assert old.pop("engine_stamp") == _ENGINE_STAMP_OLD
        assert new == old
    door_dir = mirror / "coordinator_core/warm/door"
    assert (door_dir / "door.exe").read_bytes() == b"MZ-door.exe"
    assert not list(door_dir.glob("*.tmp"))


def test_restamp_breaks_a_hardlink_instead_of_writing_through_it(tmp_path):
    mirror, engine_root = _restamp_mirror(tmp_path)
    door_dir = mirror / "coordinator_core/warm/door"
    link = tmp_path / "staged-row-prov.json"
    try:
        import os

        os.link(door_dir / "door.exe.provenance.json", link)
    except OSError:
        pytest.skip("hardlinks unavailable")
    original = link.read_text()

    assert _restamp(mirror, engine_root) is True

    assert link.read_text() == original
    assert _prov(mirror, "door.exe")["engine_stamp"] == _ENGINE_STAMP_NEW


def _mutate(mirror: Path, name: str, key: str, value) -> None:
    path = mirror / "coordinator_core/warm/door" / f"{name}.provenance.json"
    record = json.loads(path.read_text())
    record[key] = value
    path.write_text(json.dumps(record))


@pytest.mark.parametrize(
    "key",
    [
        "sources", "door_c_sha256", "rendered_source_sha256", "compile_flags",
        "compiler", "compiler_version", "python_bin", "require_warm", "image_sha256",
    ],
)
@pytest.mark.parametrize("name", ["door.exe", "door-w.exe"])
def test_restamp_refuses_each_differing_input_and_writes_nothing(tmp_path, key, name):
    mirror, engine_root = _restamp_mirror(tmp_path)
    _mutate(mirror, name, key, "changed" if key != "require_warm" else True)
    snapshot = {n: _prov(mirror, n) for n in ("door.exe", "door-w.exe")}

    assert _restamp(mirror, engine_root) is False

    assert {n: _prov(mirror, n) for n in snapshot} == snapshot


def test_restamp_refuses_a_missing_field(tmp_path):
    mirror, engine_root = _restamp_mirror(tmp_path)
    path = mirror / "coordinator_core/warm/door/door-w.exe.provenance.json"
    record = json.loads(path.read_text())
    del record["compiler_version"]
    path.write_text(json.dumps(record))

    assert _restamp(mirror, engine_root) is False
    assert _prov(mirror, "door.exe")["engine_stamp"] == _ENGINE_STAMP_OLD


def test_restamp_refuses_a_source_edit_a_tampered_image_and_missing_files(tmp_path):
    mirror, engine_root = _restamp_mirror(tmp_path)
    door_dir = mirror / "coordinator_core/warm/door"

    (door_dir / "door.exe").write_bytes(b"tampered")
    assert _restamp(mirror, engine_root) is False
    (door_dir / "door.exe").write_bytes(b"MZ-door.exe")
    assert _restamp(mirror, engine_root) is True

    mirror2, engine2 = _restamp_mirror(tmp_path / "b")
    (mirror2 / "coordinator_core/warm/door/door_core.h").write_text("// edited\n")
    assert _restamp(mirror2, engine2) is False

    mirror3, engine3 = _restamp_mirror(tmp_path / "c")
    (mirror3 / "coordinator_core/warm/door/door-w.exe").unlink()
    assert _restamp(mirror3, engine3) is False
    (mirror3 / "coordinator_core/warm/door/door.exe.provenance.json").write_text("{not json")
    assert _restamp(mirror3, engine3) is False


def test_restamp_refuses_without_platform_engine_stamp_or_compiler(tmp_path, monkeypatch):
    mirror, engine_root = _restamp_mirror(tmp_path)

    assert _restamp(mirror, engine_root, compiler="missing") is False

    (engine_root / "coordinator_core" / "_engine_stamp").unlink()
    assert _restamp(mirror, engine_root) is False

    (engine_root / "coordinator_core" / "_engine_stamp").write_text("x")
    monkeypatch.setattr(sys, "platform", "linux")
    assert _restamp(mirror, engine_root) is False
    assert _prov(mirror, "door.exe")["engine_stamp"] == _ENGINE_STAMP_OLD
