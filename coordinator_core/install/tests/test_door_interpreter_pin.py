"""The installed door launches the pinned interpreter, and a door that does not is stale."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from coordinator_core import pyresolve
from coordinator_core.install import door_install
from coordinator_core.install import door_install_posix_build as posix_build
from coordinator_core.ops import install_health_run
from coordinator_core.warm.door import build as door_build
from coordinator_core.warm.door import build_posix

pytestmark = pytest.mark.complete

_NEEDS_COMPILER = pytest.mark.skipif(
    sys.platform != "win32" and not any(shutil.which(c) for c in ("clang", "cc", "gcc")),
    reason="no C compiler",
)


@pytest.fixture(autouse=True)
def _no_ambient_pin(monkeypatch):
    monkeypatch.delenv("COORDINATOR_PYTHON", raising=False)
    monkeypatch.setattr(pyresolve, "_machine_local_get", lambda _key: None)
    pyresolve.clear_resolution_cache()
    yield
    pyresolve.clear_resolution_cache()


def _pin(monkeypatch, value) -> None:
    monkeypatch.setenv("COORDINATOR_PYTHON", str(value))
    pyresolve.clear_resolution_cache()


def _link_interpreter(directory: Path, name: str = "python3") -> Path:
    """A second path that runs: a symlink to the running interpreter."""
    directory.mkdir(parents=True, exist_ok=True)
    link = directory / name
    try:
        os.symlink(sys.executable, link)
    except OSError as exc:
        pytest.skip(f"cannot symlink an interpreter here: {exc}")
    return link


def _engine(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    return root


def _recorded(bin_dst: Path) -> str:
    return (bin_dst / door_build.PYTHON_SIDECAR_FILENAME).read_text(encoding="utf-8").strip()


def _bakes(bin_dst: Path, interpreter) -> bool:
    if sys.platform == "win32":
        return True
    image = (bin_dst / door_install.DOOR_INSTALLED_NAME).read_bytes()
    return build_posix.image_bakes_interpreter(image, interpreter)


def _status(bin_dst: Path) -> str:
    return door_install.verify_installed_provenance(bin_dst).status


def _count_builds(monkeypatch) -> list:
    builds: list = []
    real = posix_build.build_or_advise

    def _counting(*args, **kwargs):
        builds.append(kwargs.get("python_bin"))
        return real(*args, **kwargs)

    monkeypatch.setattr(posix_build, "build_or_advise", _counting)
    return builds


@_NEEDS_COMPILER
def test_pin_is_baked_and_recorded(tmp_path, monkeypatch):
    pin = _link_interpreter(tmp_path / "pinned")
    _pin(monkeypatch, pin)
    bin_dst = tmp_path / "bin"

    door_install.install_door(bin_dst, _engine(tmp_path))

    assert _recorded(bin_dst) == str(pin)
    assert _bakes(bin_dst, pin)
    assert _status(bin_dst) == "ok"


@_NEEDS_COMPILER
def test_mismatched_door_fails_health_and_is_rebuilt(tmp_path, monkeypatch, capsys):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", lambda **_kw: [])
    bin_dst = settings / "bin"
    engine = _engine(tmp_path)
    door_install.install_door(bin_dst, engine)
    assert _status(bin_dst) == "ok"

    pin = _link_interpreter(tmp_path / "pinned")
    _pin(monkeypatch, pin)
    capsys.readouterr()
    assert _status(bin_dst) == "stale"
    assert install_health_run.check_door_provenance("", "") == 1
    assert str(pin) in capsys.readouterr().err

    door_install.install_door(bin_dst, engine)

    assert _recorded(bin_dst) == str(pin)
    assert _bakes(bin_dst, pin)
    assert _status(bin_dst) == "ok"
    assert install_health_run.check_door_provenance("", "") == 0


@_NEEDS_COMPILER
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX skip-rebuild branch")
def test_second_install_at_the_same_pin_does_not_rebuild(tmp_path, monkeypatch):
    _pin(monkeypatch, _link_interpreter(tmp_path / "pinned"))
    builds = _count_builds(monkeypatch)
    bin_dst = tmp_path / "bin"
    engine = _engine(tmp_path)

    door_install.install_door(bin_dst, engine)
    door_install.install_door(bin_dst, engine)

    assert len(builds) == 1


@_NEEDS_COMPILER
def test_no_pin_keeps_the_running_interpreter(tmp_path):
    bin_dst = tmp_path / "bin"

    door_install.install_door(bin_dst, _engine(tmp_path))

    assert _recorded(bin_dst) == os.path.abspath(sys.executable)
    assert _bakes(bin_dst, sys.executable)
    assert _status(bin_dst) == "ok"


@_NEEDS_COMPILER
def test_broken_pin_warns_lands_a_door_and_does_not_recompile(tmp_path, monkeypatch, capsys):
    broken = tmp_path / "no-such-python"
    _pin(monkeypatch, broken)
    builds = _count_builds(monkeypatch)
    bin_dst = tmp_path / "bin"
    engine = _engine(tmp_path)

    door_install.install_door(bin_dst, engine)
    assert str(broken) in capsys.readouterr().err
    assert door_install.is_door_installed(bin_dst)
    assert _recorded(bin_dst) == os.path.abspath(sys.executable)
    assert _status(bin_dst) == "stale"

    door_install.install_door(bin_dst, engine)

    assert _status(bin_dst) == "stale"
    if sys.platform != "win32":
        assert len(builds) == 1


@_NEEDS_COMPILER
def test_bare_name_pin_records_the_absolute_path(tmp_path, monkeypatch):
    link = _link_interpreter(tmp_path / "pinned", "pinned-python")
    monkeypatch.setenv("PATH", f"{link.parent}{os.pathsep}{os.environ['PATH']}")
    _pin(monkeypatch, link.name)
    bin_dst = tmp_path / "bin"

    door_install.install_door(bin_dst, _engine(tmp_path))

    if sys.platform != "win32":
        assert _recorded(bin_dst) == str(link)
        assert _bakes(bin_dst, link)
    assert _status(bin_dst) == "ok"


@_NEEDS_COMPILER
@pytest.mark.skipif(sys.platform == "win32", reason="no interpreter is baked on Windows")
def test_right_sidecar_over_an_image_for_another_interpreter_is_stale(tmp_path, monkeypatch):
    bin_dst = tmp_path / "bin"
    door_install.install_door(bin_dst, _engine(tmp_path))
    pin = _link_interpreter(tmp_path / "pinned")
    door_build.write_python_sidecar(bin_dst / door_install.DOOR_INSTALLED_NAME, pin)
    _pin(monkeypatch, pin)

    assert _status(bin_dst) == "stale"


@pytest.mark.parametrize("status", ["unrecorded", "unverifiable"])
def test_pin_mismatch_is_stale_when_image_currency_is_unknown(tmp_path, monkeypatch, status):
    monkeypatch.setattr(
        door_install, "_image_provenance", lambda _bin: door_install.ProvenanceVerdict(status, "unknown")
    )
    _pin(monkeypatch, _link_interpreter(tmp_path / "pinned"))
    door_build.write_python_sidecar(tmp_path / door_install.DOOR_INSTALLED_NAME, tmp_path / "other-python")

    assert _status(tmp_path) == "stale"


def _configure(monkeypatch, value) -> None:
    """Sets machine-local `coordinator.python`, with no env override."""
    monkeypatch.setattr(
        pyresolve, "_machine_local_get", lambda key: str(value) if key == "coordinator.python" else None
    )


def _build_windows_door(tmp_path, monkeypatch, **kwargs) -> Path:
    """`build.build` with the compiler stood in; returns the door.exe path."""
    monkeypatch.setattr(door_build, "_find_compiler", lambda _c: ("clang", "clang"))
    monkeypatch.setattr(door_build, "_compiler_version", lambda _k, _p: "stub")
    monkeypatch.setattr(
        door_build, "_compile", lambda _k, _p, _src, target, **_kw: target.write_bytes(b"MZ stub")
    )
    return door_build.build(_engine(tmp_path), output=tmp_path / "out" / "door.exe", **kwargs)


def _build_posix_door(tmp_path, **kwargs) -> Path:
    (tmp_path / "out").mkdir(exist_ok=True)
    return build_posix.build(_engine(tmp_path), output=tmp_path / "out" / "door", **kwargs)


def test_windows_builder_takes_the_configured_interpreter(tmp_path, monkeypatch):
    pin = _link_interpreter(tmp_path / "pinned")
    _configure(monkeypatch, pin)
    (tmp_path / "out").mkdir()

    door = _build_windows_door(tmp_path, monkeypatch)

    assert _recorded(door.parent) == str(pin)


def test_windows_builder_keeps_the_running_interpreter_with_none_configured(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()

    door = _build_windows_door(tmp_path, monkeypatch)

    assert _recorded(door.parent) == os.path.abspath(sys.executable)


def test_windows_builder_explicit_interpreter_wins(tmp_path, monkeypatch):
    _configure(monkeypatch, _link_interpreter(tmp_path / "pinned"))
    chosen = _link_interpreter(tmp_path / "chosen")
    (tmp_path / "out").mkdir()

    door = _build_windows_door(tmp_path, monkeypatch, python_bin=chosen)

    assert _recorded(door.parent) == str(chosen)


@_NEEDS_COMPILER
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX builder")
def test_posix_builder_bakes_and_records_the_configured_interpreter(tmp_path, monkeypatch):
    pin = _link_interpreter(tmp_path / "pinned")
    _configure(monkeypatch, pin)

    door = _build_posix_door(tmp_path)

    assert _recorded(door.parent) == str(pin)
    assert build_posix.image_bakes_interpreter(door.read_bytes(), pin)


@_NEEDS_COMPILER
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX builder")
def test_posix_builder_keeps_the_running_interpreter_with_none_configured(tmp_path):
    door = _build_posix_door(tmp_path)

    assert _recorded(door.parent) == os.path.abspath(sys.executable)
    assert build_posix.image_bakes_interpreter(door.read_bytes(), sys.executable)


@_NEEDS_COMPILER
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX builder")
def test_posix_builder_explicit_interpreter_wins(tmp_path, monkeypatch):
    _configure(monkeypatch, _link_interpreter(tmp_path / "pinned"))
    chosen = _link_interpreter(tmp_path / "chosen")

    door = _build_posix_door(tmp_path, python_bin=chosen)

    assert _recorded(door.parent) == str(chosen)
    assert build_posix.image_bakes_interpreter(door.read_bytes(), chosen)


def test_builder_warns_and_uses_the_running_interpreter_on_a_broken_pin(tmp_path, monkeypatch, capsys):
    broken = tmp_path / "no-such-python"
    _configure(monkeypatch, broken)
    (tmp_path / "out").mkdir()

    door = _build_windows_door(tmp_path, monkeypatch)

    assert _recorded(door.parent) == os.path.abspath(sys.executable)
    assert str(broken) in capsys.readouterr().err


def test_provenance_defaults_to_the_configured_interpreter(tmp_path, monkeypatch):
    pin = tmp_path / "pinned" / "python3"
    pin.parent.mkdir()
    pin.write_bytes(b"")
    _configure(monkeypatch, pin)
    monkeypatch.setattr(pyresolve, "_validate_interpreter", lambda _path: True)
    monkeypatch.setattr(door_build, "_compiler_version", lambda _k, _p: "stub")
    exe = tmp_path / "door.exe"
    exe.write_bytes(b"image")

    record = door_build.write_provenance(
        exe, "clang", "clang", _engine(tmp_path), rendered_source_sha256="0" * 64
    )

    recorded = json.loads(record.read_text(encoding="utf-8"))["python_bin"]
    assert door_build.expand_python_bin(recorded) == pin.resolve()


def test_image_match_is_whole_string_only():
    path = os.path.abspath(os.path.join("opt", "bin", "python3"))
    framed = b"x\0" + os.fsencode(path) + b"\0y"
    longer = b"x\0/prefix" + os.fsencode(path) + b"\0y"

    assert build_posix.image_bakes_interpreter(framed, path)
    assert not build_posix.image_bakes_interpreter(longer, path)


def _win32_install(tmp_path, monkeypatch) -> Path:
    """`install_door`'s Windows branch over a stand-in committed prebuilt."""
    monkeypatch.setattr(door_install.sys, "platform", "win32")
    monkeypatch.setattr(door_install, "_sweep_displaced_images", lambda _bin: [])
    prebuilt = tmp_path / "door.exe"
    image = door_install.NATIVE_IMAGE_MAGIC[0] + b"committed prebuilt" * 4
    prebuilt.write_bytes(image)
    record = tmp_path / "door.exe.provenance.json"
    record.write_text(json.dumps({"image_sha256": hashlib.sha256(image).hexdigest()}), encoding="utf-8")
    monkeypatch.setattr(door_install, "_PREBUILT_DOOR_EXE", prebuilt)
    monkeypatch.setattr(door_install, "_PREBUILT_PROVENANCE", record)
    monkeypatch.setattr(door_install, "_PREBUILT_WINDOWLESS_EXE", tmp_path / "absent-door-w.exe")
    monkeypatch.setattr(door_install, "_install_windowless_image", lambda *_a, **_kw: None)
    monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", lambda **_kw: [])
    bin_dst = tmp_path / "bin"
    door_install.install_door(
        bin_dst, _engine(tmp_path), launch_probe=lambda _image: (True, ""), forwarder_route="native"
    )
    return bin_dst


def test_windows_windowless_pin_records_the_console_sibling(tmp_path, monkeypatch):
    windowless = _link_interpreter(tmp_path / "pinned", "pythonw.exe")
    console = _link_interpreter(tmp_path / "pinned", "python.exe")
    monkeypatch.setattr(pyresolve, "_console_sibling", lambda _path: str(console))
    _pin(monkeypatch, windowless)

    bin_dst = _win32_install(tmp_path, monkeypatch)

    assert _recorded(bin_dst) == str(console)
    assert _status(bin_dst) == "ok"


def test_windows_sidecar_mismatch_is_stale(tmp_path, monkeypatch):
    _pin(monkeypatch, _link_interpreter(tmp_path / "pinned"))
    bin_dst = _win32_install(tmp_path, monkeypatch)
    assert _status(bin_dst) == "ok"
    door_build.write_python_sidecar(bin_dst / door_install.DOOR_INSTALLED_NAME, tmp_path / "other-python")

    assert _status(bin_dst) == "stale"
    with pytest.raises(door_install.DoorInstallError, match="STALE.*other-python"):
        door_install.install_door(bin_dst, tmp_path / "engine", check_only=True)
