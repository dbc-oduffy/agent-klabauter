"""A routed op is answered by the release's native engine; whatever stands in its way, Python answers.

Drives a door built here under its default name, with the program this release carries for this system.
The stub entrypoint prints `FALLBACK_MARKER`, so its presence means the Python engine was asked.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import native_engine
from coordinator_core.warm.tests.door_test_support import FALLBACK_MARKER, door_default_entrypoint, make_stub_engine_root
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_NATIVE = Path(__file__).resolve().parents[3] / "native"
_OP = "records.query"
_COMMAND = "mint-deliverable-id"
_CALL = [_OP, json.dumps({"type": "handoff", "format": "json"})]


@pytest.fixture(scope="module")
def door(tmp_path_factory) -> Path:
    if sys.platform == "win32":
        from coordinator_core.warm.door import build as door_build
    else:
        from coordinator_core.warm.door import build_posix as door_build
    if not any(shutil.which(c) for c in ("clang", "cc", "gcc", "cl")):
        pytest.skip("no C compiler")
    folder = tmp_path_factory.mktemp("door")
    suffix = ".exe" if sys.platform == "win32" else ""
    return door_build.build(make_stub_engine_root(folder), output=folder / (door_default_entrypoint() + suffix))


@pytest.fixture
def box(door, tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    system = native_engine.target()
    if system is None or not (_NATIVE / system / "routes.txt").is_file():
        pytest.skip("this release carries no native engine for this system")
    root = make_stub_engine_root(tmp_path)
    shutil.copytree(_NATIVE / system, root / "coordinator_core" / "native" / system)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, **no_console_creationflags())
    home = tmp_path / "home"

    def call(*argv: str, door: Path = door, **extra: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_")}
        env.update(COORDINATOR_SETTINGS_HOME=str(home), COORDINATOR_DOOR_ENGINE_ROOT=str(root),
                   COORDINATOR_WARM_RUNTIME_BASE=str(tmp_path / "rt"), **extra)
        return subprocess.run([str(door), *argv], cwd=repo, env=env, capture_output=True, text=True,
                              timeout=60, **no_console_creationflags())

    return root, home, call


def _kept(home: Path) -> Path:
    folder = next(p for p in (home / "native").iterdir() if len(p.name) == 64)
    return folder / ("engine.dll" if sys.platform == "win32" else "engine")


def _python_answered(result) -> bool:
    return FALLBACK_MARKER in result.stdout


def test_a_routed_op_is_answered_natively(box):
    root, home, call = box
    native_engine.install(root, home)
    result = call(*_CALL)
    assert not _python_answered(result), result.stderr
    assert "result" in json.loads(result.stdout)
    assert result.returncode == 0


def test_python_answers_an_op_or_option_the_native_engine_does_not_take(box):
    root, home, call = box
    native_engine.install(root, home)
    assert _python_answered(call("handoff.close", "{}"))
    assert _python_answered(call(_OP, "--describe"))


def test_python_answers_while_nothing_is_installed(box):
    _, _, call = box
    assert _python_answered(call(*_CALL))


def test_the_switch_turns_it_off_and_on(box):
    root, home, call = box
    native_engine.install(root, home)
    native_engine.switch(home, on=False)
    assert _python_answered(call(*_CALL))
    native_engine.install(root, home)
    assert _python_answered(call(*_CALL)), "an install must not turn it on again"
    native_engine.switch(home, on=True)
    assert not _python_answered(call(*_CALL))
    assert _python_answered(call(*_CALL, COORDINATOR_NATIVE="0"))


def test_a_routed_command_is_answered_natively_under_its_own_name_only(box, door):
    root, home, call = box
    native_engine.install(root, home)
    stub = root / "coordinator" / "bin"
    for name in (_COMMAND, "some-other-command"):
        shutil.copy(stub / f"{door_default_entrypoint()}.py", stub / f"{name}.py")
        shutil.copy(door, home / (name + door.suffix))
    mint = [_COMMAND, "--slug", "one-two"]
    result = call(*mint[1:], door=home / (_COMMAND + door.suffix))
    assert re.fullmatch(r"dlv-one-two-[0-9a-f]{6}\n", result.stdout), result
    assert result.returncode == 0
    assert _python_answered(call(*mint[1:], door=home / ("some-other-command" + door.suffix)))
    assert _python_answered(call(*mint))
    native_engine.switch(home, on=False)
    assert _python_answered(call(*mint[1:], door=home / (_COMMAND + door.suffix)))


def test_a_copy_that_does_not_start_is_named_and_python_answers(box):
    root, home, call = box
    native_engine.install(root, home)
    _kept(home).write_bytes(b"\x00not a program\x00" * 64)
    result = call(*_CALL)
    assert _python_answered(result)
    assert "native engine did not" in result.stderr


def test_a_program_that_does_not_match_its_routes_is_never_kept(box):
    root, home, call = box
    folder = root / "coordinator_core" / "native" / native_engine.target()
    program = native_engine.read_release(folder).program
    program.write_bytes(program.read_bytes() + b"x")
    with pytest.raises(native_engine.NativeEngineError):
        native_engine.install(root, home)
    assert _python_answered(call(*_CALL))


def test_a_route_the_program_lacks_is_never_kept(box):
    root, home, _ = box
    routes = root / "coordinator_core" / "native" / native_engine.target() / "routes.txt"
    routes.write_text(routes.read_text(encoding="utf-8") + "route no.such.op\n", encoding="utf-8")
    with pytest.raises(native_engine.NativeEngineError, match="no.such.op"):
        native_engine.install(root, home)
    assert not [p for p in (home / "native").iterdir()]


def test_a_damaged_copy_is_replaced(box):
    root, home, call = box
    native_engine.install(root, home)
    _kept(home).write_bytes(b"x")
    native_engine.install(root, home)
    assert not _python_answered(call(*_CALL))


def test_old_copies_go_but_never_one_that_runs(box, monkeypatch):
    root, home, _ = box
    copies = []
    for age, name in enumerate("abcdef"):
        copies.append(home / "native" / (name * 64))
        copies[-1].mkdir(parents=True)
        (copies[-1] / "engine").write_text("x")
        os.utime(copies[-1], (1000 - age, 1000 - age))
    runs = os.path.normcase(os.path.realpath(copies[5] / "engine"))
    monkeypatch.setattr(native_engine, "_running", lambda: None)
    native_engine.install(root, home)
    assert all(c.exists() for c in copies), "nobody could say what runs"
    monkeypatch.setattr(native_engine, "_running", lambda: {runs})
    native_engine.install(root, home)
    assert [c.exists() for c in copies] == [True, True, True, False, False, True]


def test_a_published_engine_takes_its_program_from_the_folder_that_was_named(box, tmp_path):
    root, home, call = box
    system = native_engine.target()
    carried, owner = root / "coordinator_core" / "native" / system, tmp_path / "owner"
    shutil.copytree(carried, owner / system)
    release = native_engine.read_release(carried)
    for file in filter(None, (release.program, release.starter)):
        file.unlink()
    assert "no folder with one is named" in native_engine.install(root, home)
    assert _python_answered(call(*_CALL)) and _start(root, home) == []
    assert release.sha256[:12] in native_engine.install(root, home, str(owner))
    assert not _python_answered(call(*_CALL))

    shutil.rmtree(home / "native" / release.sha256)
    assert release.sha256[:12] in native_engine.install(root, home), "the folder is remembered"
    shutil.rmtree(home / "native" / release.sha256)
    program = owner / system / release.program.name
    program.write_bytes(program.read_bytes() + b"x")
    with pytest.raises(native_engine.NativeEngineError, match="another build"):
        native_engine.install(root, home)
    assert _python_answered(call(*_CALL)) and _start(root, home) == []

    program.unlink()
    assert "Python answers" in native_engine.install(root, home)
    assert "no folder" in native_engine.install(root, home, "")
    with pytest.raises(native_engine.NativeEngineError, match="is no folder"):
        native_engine.install(root, home, str(tmp_path / "absent"))


def _start(root: Path, home: Path, **extra: str) -> list[str]:
    """What `run_instead` ran in place of Python; empty when Python is to do the work."""
    code = ("import os, sys; from coordinator_core.install import native_engine as n;"
            "shown = lambda argv: (print(*argv, sep='\\n', flush=True), os._exit(0));"
            "os.execv = lambda path, argv: shown(argv);"
            "popen = n.subprocess.Popen;"
            "n.subprocess.Popen = lambda argv, **k: shown(argv) if 'serve' in argv else popen(argv, **k);"
            f"n.run_instead({str(root)!r}, 'serve', '--root', 'r')")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_")}
    env.update(COORDINATOR_SETTINGS_HOME=str(home), PYTHONPATH=str(_NATIVE.parents[1]), **extra)
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60,
                          check=True, **no_console_creationflags())
    return done.stdout.splitlines()


def test_the_server_is_native_only_where_the_release_says_so_and_it_is_on(box):
    root, home, _ = box
    routes = root / "coordinator_core" / "native" / native_engine.target() / "routes.txt"
    lines = [line for line in routes.read_text(encoding="utf-8").splitlines() if line != "serve"]
    routes.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _start(root, home) == []
    routes.write_text("\n".join([*lines, "serve"]) + "\n", encoding="utf-8")
    program, *args = _start(root, home)
    assert Path(program).parent == _kept(home).parent and args == ["serve", "--root", "r"]
    assert _start(root, home, COORDINATOR_NATIVE="off") == []
    native_engine.switch(home, on=False)
    assert _start(root, home) == []


def test_the_switch_ends_only_when_the_wanted_server_answers_and_calls_wait_that_long(tmp_path, monkeypatch):
    """`restart.marker` has the door wait. A server that some caller started meanwhile is ended, not taken for the wanted one.
    The start is the client's own: it sets the import path, without which each worker of a Python server dies."""
    from coordinator_core.warm import breadcrumb, client

    script = tmp_path / "coordinator_core" / "warm" / "server.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    marker, seen, servers = tmp_path / "restart.marker", [], iter([{"pid": 1}, {"pid": 2, "program": "engine"}])
    running = {"pid": 0}

    def note(what):
        seen.append((what, marker.exists()))

    def start(root, script, **_):
        assert root == str(tmp_path)
        note(Path(script).name)
        running.clear()
        running.update(next(servers))

    monkeypatch.setattr(breadcrumb, "svc_dir", lambda _: tmp_path)
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _: running)
    monkeypatch.setattr(breadcrumb, "_breadcrumb_pair_answers", lambda _: True)
    monkeypatch.setattr(native_engine, "_stop_server", lambda *_: note("stopped"))
    monkeypatch.setattr(native_engine, "_stop_strays", lambda *_: note("strays"))
    monkeypatch.setattr(client, "spawn_detached", start)
    native_engine._change_server(tmp_path, tmp_path, native=True)
    assert seen == [(what, True) for what in ("stopped", "strays", "server.py")] * 2
    assert not marker.exists()


@pytest.mark.parametrize("was_up", [True, False])
@pytest.mark.parametrize("fails", [False, True])
def test_the_front_door_comes_back_after_the_swap_if_it_was_up(tmp_path, monkeypatch, was_up, fails):
    from coordinator_core.warm import engine_roll, front_door, supervisor

    seen, alive = [], {"door": was_up}

    def swap(*_):
        alive["door"] = False
        seen.append("swap")
        if fails:
            raise OSError("no")

    monkeypatch.setattr(front_door, "read_discovery", lambda root: {"pid": 1})
    monkeypatch.setattr(front_door, "discovery_is_live", lambda _: alive["door"])
    monkeypatch.setattr(supervisor, "ensure_listener", lambda root: seen.append(("listener", root)))
    monkeypatch.setattr(engine_roll, "wait_for_front_door", lambda root: seen.append(("door", root)) or 0.1)
    monkeypatch.setattr(native_engine, "_swap_server", swap)
    with pytest.raises(OSError) if fails else contextlib.nullcontext():
        native_engine._change_server(tmp_path, tmp_path, native=True)
    assert seen == ["swap"] + ([("listener", tmp_path), ("door", tmp_path)] if was_up else [])


def test_a_python_server_that_the_record_does_not_name_is_ended(tmp_path, monkeypatch):
    from coordinator_core.warm import breadcrumb

    script = tmp_path / "coordinator_core" / "warm" / "server.py"
    script.parent.mkdir(parents=True)
    script.write_text("import time; print('up', flush=True); time.sleep(60)", encoding="utf-8")
    record = {}
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _: record)
    with subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, **no_console_creationflags()) as stray:
        stray.stdout.readline()
        record["pid"] = stray.pid
        native_engine._stop_strays(tmp_path)
        assert stray.poll() is None, "the recorded server may still be at work"
        record.clear()
        native_engine._stop_strays(tmp_path)
        stray.wait(timeout=10)  # it would sleep for a minute


@pytest.mark.parametrize("running, replaced", [("Python's", True), ("an older program", True), ("this program", False)])
def test_an_install_replaces_a_server_that_was_there_before_the_program(box, monkeypatch, running, replaced):
    from coordinator_core.warm import breadcrumb

    root, home, _ = box
    native_engine.install(root, home)
    program = {"an older program": home / "native" / "0" / "engine", "this program": _kept(home)}.get(running)
    changed = []
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _: {"pid": 1, **({"program": str(program)} if program else {})})
    monkeypatch.setattr(breadcrumb, "_breadcrumb_pair_answers", lambda _: True)
    monkeypatch.setattr(native_engine, "_change_server", lambda *_: changed.append(1))
    native_engine.install(root, home)
    assert bool(changed) is replaced


@pytest.mark.parametrize("off", ["", "off"])
def test_the_roll_is_native_unless_switched_off(box, off):
    """`engine_roll.py --hold` sets the hold either way, and only the native one makes its copy."""
    root, home, _ = box
    script = root / "coordinator_core" / "warm" / "engine_roll.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    text = (_NATIVE.parent / "warm" / "engine_roll.py").read_text(encoding="utf-8")
    here = "Path(__file__).resolve().parent\n    sys.path[:] = [str(_here.parents[1])]"
    assert here in text
    script.write_text(text.replace(here, here.replace("[str(_here.parents[1])]", f"[{str(_NATIVE.parents[1])!r}]")),
                      encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_")}
    env.update(COORDINATOR_SETTINGS_HOME=str(home), **({"COORDINATOR_NATIVE": off} if off else {}))
    done = subprocess.run([sys.executable, str(script), "--hold", "a trial"], env=env, capture_output=True, text=True,
                          timeout=60, **no_console_creationflags())
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["outcome"] == "hold_set"
    assert (home / "native").exists() is not bool(off)
    assert "a trial" in (home / "machine-local" / "engine-roll-hold.json").read_text(encoding="utf-8")


def test_nothing_is_written_while_machine_changes_are_disabled(box, monkeypatch):
    root, home, _ = box
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    with pytest.raises(native_engine.NativeEngineError):
        native_engine.install(root, home)
    assert not (home / "native").exists()
