"""Puts this box's native engine where the door starts it, after checking it; one switch turns it off.

    python -m coordinator_core.install.native_engine [install|off|on|status] [--engine-root DIR] [--programs DIR]

A release carries `coordinator_core/native/<system>/`: the program and `routes.txt` (`sha256`, `source`,
one `route` line per op it answers, one `command` line per command, and `serve` when it is also the resident
server). `install` checks the hash, starts the program once, and keeps it in `<settings-home>/native/<sha256>/`;
`door_try_native` in door.c and door_posix.c runs that copy for whatever is routed, and `run_instead` lets it
take the place of the Python server. Without a good copy the Python engine answers, so an older release goes
back to its own copy.
A published engine has `routes.txt` and no program. `--programs DIR` (setup.py: `--native-programs DIR`) names a folder
with `<system>/` as above to take it from, and is remembered in `<settings-home>/native/PROGRAMS` for later upgrades;
an empty DIR forgets it. The hash in the engine's own `routes.txt` decides, so a program of another build is refused.
`off` writes `<settings-home>/native/DISABLED`, which the door reads on every routed call, ends the server and
starts the one that is now wanted; calls that come in between wait for it.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.install.write_surface import ShapedClause, WriteSurfaceDeclaration, WriteSurfaceEntry

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="native-engine",
    source_module="coordinator_core.install.native_engine",
    clauses=(
        ShapedClause(
            discovered_by="install (settings_home / 'native')",
            entry_template=WriteSurfaceEntry(kind="file-path", path="<settings-home>/native/"),
        ),
    ),
)

#: invariant: door_core.h :: DOOR_NATIVE_TARGET names the same folders.
_TARGETS = {
    ("win32", "amd64"): "windows-x64",
    ("darwin", "arm64"): "macos-arm64",
    ("linux", "x86_64"): "linux-x64",
}
_KEPT_COPIES = 4
_START_TIMEOUT_S = 30
DISABLED = "DISABLED"
#: Holds the path of the owner's folder of programs.
PROGRAMS = "PROGRAMS"


class NativeEngineError(RuntimeError):
    """The native engine of this release cannot be used here; the Python engine answers."""


class NoneCarried(NativeEngineError):
    """There is none for this system, in the release or in a folder that the owner named."""


class Release(NamedTuple):
    program: Path
    sha256: str
    source: str
    routes: tuple[str, ...]
    commands: tuple[str, ...]
    #: Windows: starts the DLL as a program of its own.
    starter: Optional[Path]
    starter_sha256: str
    serves: bool

    @property
    def runs(self) -> str:
        """The name of the file that a process is started from."""
        return (self.starter or self.program).name


def target() -> Optional[str]:
    return _TARGETS.get((sys.platform, platform.machine().lower()))


def read_release(folder: Path) -> Release:
    fields: dict[str, list[str]] = {"sha256": [], "source": [], "route": [], "command": []}
    for line in (folder / "routes.txt").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition(" ")
        fields.setdefault(key, []).append(value)
    if len(fields["sha256"]) != 1 or len(fields["source"]) != 1:
        raise NativeEngineError(f"{folder / 'routes.txt'} needs one sha256 and one source line")
    windows = folder.name.startswith("windows")
    if windows and len(fields.get("starter", [])) != 1:
        raise NativeEngineError(f"{folder / 'routes.txt'} needs one starter line")
    return Release(folder / ("engine.dll" if windows else "engine"), fields["sha256"][0], fields["source"][0],
                   tuple(fields["route"]), tuple(fields["command"]), folder / "engine.exe" if windows else None,
                   fields["starter"][0] if windows else "", "serve" in fields)


def _folder(home: Path) -> Path:
    """The folder of kept copies, made if absent. Refuses under COORDINATOR_DISABLE_MACHINE_MUTATION."""
    from coordinator_core.install.substrate import _refuse_machine_mutation

    folder = Path(home) / "native"
    blocked = _refuse_machine_mutation(str(folder), what="change the native engine", check_temp_path=False)
    if blocked:
        raise NativeEngineError(blocked)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_good(folder: Path, release: Release) -> bool:
    try:
        return _digest(folder / release.program.name) == release.sha256 and (
            release.starter is None or _digest(folder / release.starter.name) == release.starter_sha256)
    except OSError:
        return False


def _listed(program: Path) -> set[str]:
    """The ops it has, and `command <name>` for each command."""
    try:
        done = subprocess.run([str(program), "--list"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=_START_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NativeEngineError(f"it does not start here: {exc}") from exc
    if done.returncode:
        raise NativeEngineError(f"it does not start here: exit {done.returncode} {done.stderr.strip()[:300]}")
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    return {line if line.startswith("command ") else line.split()[0] for line in lines}


def _running() -> Optional[set[str]]:
    """The programs of all processes, or None when nobody can say."""
    try:
        import psutil
    except ImportError:
        return None
    return {os.path.normcase(p.info["exe"]) for p in psutil.process_iter(["exe"]) if p.info["exe"]}


def _prune(folder: Path, keep: Path) -> None:
    copies = [p for p in folder.iterdir() if len(p.name) == 64 and p.is_dir()]
    copies.sort(key=lambda p: (p == keep, p.stat().st_mtime), reverse=True)
    old = copies[_KEPT_COPIES:]
    running = _running() if old else None
    for copy in old if running is not None else ():
        # trap: a server whose own file is gone can no longer start another program.
        if not any(os.path.normcase(os.path.realpath(f)) in running for f in copy.iterdir()):
            shutil.rmtree(copy, ignore_errors=True)


def programs_folder(home: Path) -> Optional[Path]:
    try:
        named = (Path(home) / "native" / PROGRAMS).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return Path(named) if named else None


def name_programs_folder(home: Path, folder: str) -> None:
    """Remember where this box finds programs that its engine does not carry; an empty name forgets it."""
    if folder and not Path(folder).expanduser().is_dir():
        raise NativeEngineError(f"{folder} is no folder")
    kept = _folder(home) / PROGRAMS
    if folder:
        kept.write_text(f"{Path(folder).expanduser().resolve()}\n", encoding="utf-8")
    else:
        kept.unlink(missing_ok=True)


def _source_of(release: Release, carried: Path, home: Path) -> Path:
    """The folder with this release's program: the engine's own, else the owner's."""
    if release.program.exists():
        if not _is_good(carried, release):
            raise NativeEngineError(f"{carried} does not match its routes.txt")
        return carried
    named = programs_folder(home)
    if named is None:
        raise NoneCarried(f"this engine carries no native program for {carried.name}, and no folder with one is named "
                          "(--native-programs DIR); Python answers")
    offered = named / carried.name
    if not (offered / release.program.name).exists():
        raise NoneCarried(f"{offered} has no native program; Python answers")
    if not _is_good(offered, release):
        raise NativeEngineError(f"{offered} holds the program of another build. This engine needs "
                                f"{release.sha256[:12]}, built from {release.source[:12]}; Python answers")
    return offered


def _in_place(engine_root: Path, home: Path) -> tuple[Release, Path]:
    """The release's program and the folder of its good copy, which is made if it is absent."""
    system = target()
    carried = Path(engine_root) / "coordinator_core" / "native" / (system or "-")
    if system is None or not (carried / "routes.txt").is_file():
        raise NoneCarried(f"this release carries no native engine for {sys.platform} {platform.machine()}")
    release = read_release(carried)
    copy = Path(home) / "native" / release.sha256
    if _is_good(copy, release):
        return release, copy
    source = _source_of(release, carried, home)
    folder = _folder(home)
    # invariant: the door runs whatever is in the folder of the final name, so that name appears only after the check.
    fresh = folder / f"new-{os.getpid()}"
    shutil.rmtree(fresh, ignore_errors=True)
    try:
        fresh.mkdir()
        for file in filter(None, (release.program, release.starter)):
            (fresh / file.name).write_bytes((source / file.name).read_bytes())
            (fresh / file.name).chmod(0o755)
        missing = {*release.routes, *(f"command {name}" for name in release.commands)} - _listed(fresh / release.runs)
        if missing:
            raise NativeEngineError(f"it does not have what is routed to it: {', '.join(sorted(missing))}")
        try:
            os.rename(fresh, copy)
        except OSError:
            # Another start was first, or the copy there is damaged.
            if not _is_good(copy, release):
                shutil.rmtree(copy)
                os.rename(fresh, copy)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    return release, copy


def install(engine_root: Path, home: Path, programs: Optional[str] = None) -> str:
    """Check and keep the native engine of `engine_root`; return what was done. Raises when it cannot be used."""
    from coordinator_core.install.resolution_journal import record_resolution

    if programs is not None:
        name_programs_folder(home, programs)
    try:
        release, copy = _in_place(engine_root, home)
    except NoneCarried as why:
        return str(why)
    folder = _folder(home)
    os.utime(copy)
    _prune(folder, copy)
    record_resolution("native-engine", 0, [WriteSurfaceEntry(kind="file-path", path=str(copy))])
    state = "off" if (folder / DISABLED).exists() else "on"
    if state == "on" and release.serves:
        _replace_python_server(engine_root, home, copy)
    routed = f"{len(release.routes)} op(s) and {len(release.commands)} command(s) routed"
    return (f"native engine {release.sha256[:12]} ({target()}) in place, {routed}, "
            f"{'also the server, ' if release.serves else ''}{state}")


def is_off(home: Path) -> bool:
    setting = os.environ.get("COORDINATOR_NATIVE", "").lower()
    return setting in ("0", "false", "no", "off") or (Path(home) / "native" / DISABLED).exists()


def run_instead(engine_root: str, *args: str, wait: bool = False) -> None:
    """Hand this process's work to the native engine: `engine <args>`. Returns when Python is to do it.

    For a script's own start only: on success this process ends, with the program's status when `wait`.
    """
    if os.environ.pop("COORDINATOR_NATIVE_SERVER_FAILED", None):  # it was here, could not serve and started us
        return
    home = settings_home()
    try:
        folder = Path(engine_root) / "coordinator_core" / "native" / (target() or "-")
        if not (folder / "routes.txt").is_file() or is_off(home) or not read_release(folder).serves:
            return
        release, copy = _in_place(Path(engine_root), home)
        argv = [str(copy / release.runs), *args]
        if os.name != "nt":
            os.execv(argv[0], argv)
        if wait:
            from coordinator_core.win_portability import no_console_passthrough_kwargs

            sys.exit(subprocess.call(argv, **no_console_passthrough_kwargs()))
        # external-constraint: Windows has no exec. No window, a group of its own, out of the starter's job if it may.
        nul = subprocess.DEVNULL
        for flags in (0x09000200, 0x08000200):
            try:
                subprocess.Popen(argv, stdin=nul, stdout=nul, stderr=nul, creationflags=flags)
                sys.exit(0)
            except PermissionError:
                pass
    except NoneCarried:
        return
    except (NativeEngineError, OSError) as exc:
        print(f"native engine not in use: {exc}", file=sys.stderr)


def _is_native_server(engine_root: Path, home: Path) -> bool:
    """Whether the server of this engine is to be the native one now that native is on."""
    try:
        return _in_place(engine_root, home)[0].serves
    except (NativeEngineError, OSError):
        return False


def _replace_python_server(engine_root: Path, home: Path, copy: Path) -> None:
    """An install starts a server before the program is in place; without this, that one serves until it is idle."""
    from coordinator_core.warm import breadcrumb

    running = breadcrumb.read_breadcrumb(engine_root)
    if running and not str(running.get("program", "")).startswith(str(copy)) and (
            breadcrumb._breadcrumb_pair_answers(engine_root)):
        _change_server(engine_root, home, True)


def _change_server(engine_root: Path, home: Path, native: bool) -> None:
    """End the running server and start the one that is wanted now, with the front door if it was up."""
    from coordinator_core.warm import front_door, supervisor
    from coordinator_core.warm.engine_roll import wait_for_front_door

    door = front_door.read_discovery(engine_root)
    had_door = door is not None and front_door.discovery_is_live(door)
    try:
        _swap_server(engine_root, home, native)
    finally:
        # trap: the stop ends the HTTP listener and the front door too, and nothing else starts the door again.
        if had_door:
            supervisor.ensure_listener(engine_root)
            if wait_for_front_door(engine_root) is None:
                print("the front door does not answer again", file=sys.stderr)


def _swap_server(engine_root: Path, home: Path, native: bool) -> None:
    """Calls that come in between wait for the new server."""
    from coordinator_core.warm import breadcrumb
    from coordinator_core.warm.client import SERVER_ENTRY_SCRIPT, spawn_detached
    from coordinator_core.warm.handover import RESTART_MARKER_NAME

    script = Path(engine_root) / "coordinator_core" / "warm" / "server.py"
    if not script.is_file() or (breadcrumb.read_breadcrumb(engine_root) is None and not _strays(engine_root)):
        _stop_server(engine_root, home)
        return
    marker = breadcrumb.svc_dir(engine_root) / RESTART_MARKER_NAME
    done = threading.Event()

    def hold() -> None:  # external-constraint: the door takes a marker of more than ten seconds for a left one
        while True:
            marker.touch()
            if done.wait(2):
                return

    holding = threading.Thread(target=hold)
    marker.touch()
    holding.start()
    try:
        for _ in range(3):
            _stop_server(engine_root, home)
            _stop_strays(engine_root)
            # trap: started by hand, without the import path that this starter sets, every worker of the Python server dies.
            spawn_detached(str(engine_root), SERVER_ENTRY_SCRIPT)
            until = time.monotonic() + 10
            while time.monotonic() < until:
                if breadcrumb._breadcrumb_pair_answers(engine_root):
                    if bool((breadcrumb.read_breadcrumb(engine_root) or {}).get("program")) is native:
                        return
                    break
                time.sleep(0.05)
        print("the wanted server does not answer yet; the next call starts it", file=sys.stderr)
    finally:
        done.set()
        holding.join()
        marker.unlink(missing_ok=True)


def _strays(engine_root: Path) -> list:
    """Python servers that the record does not name. Callers start some while no server answers, and one that has
    booted retires whichever server it finds. The recorded one, if it still finishes its work, is not among them."""
    try:
        import psutil

        from coordinator_core.warm import breadcrumb
        from coordinator_core.warm.pair_stop import ROLE_SERVER, ROLE_SUPERVISOR, find_pair_processes

        recorded = (breadcrumb.read_breadcrumb(engine_root) or {}).get("pid")
        strays = []
        for one in find_pair_processes(Path(engine_root)):
            if one.role in (ROLE_SUPERVISOR, ROLE_SERVER) and one.pid != recorded:
                with contextlib.suppress(psutil.Error):
                    strays.append(psutil.Process(one.pid))
        return strays
    except (ImportError, OSError) as exc:
        print(f"no search for other servers: {exc}", file=sys.stderr)
        return []


def _stop_strays(engine_root: Path) -> None:
    strays = _strays(engine_root)
    if not strays:
        return
    import psutil

    for stray in strays:
        with contextlib.suppress(psutil.Error):
            stray.terminate()
    for stray in psutil.wait_procs(strays, timeout=2)[1]:
        with contextlib.suppress(psutil.Error):
            stray.kill()


def _stop_server(engine_root: Path, home: Path) -> None:
    """End the resident server, native or Python: the native stop knows both."""
    try:
        release, copy = _in_place(engine_root, home)
        if release.serves:
            stop = [str(copy / release.runs), "warm-engine-stop", "--root", str(engine_root), "--stop-only"]
            from coordinator_core.win_portability import no_console_passthrough_kwargs

            subprocess.run(stop, stdin=subprocess.DEVNULL, timeout=_START_TIMEOUT_S, **no_console_passthrough_kwargs())
    except NoneCarried:
        return
    except (NativeEngineError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"the server was not stopped: {exc}", file=sys.stderr)


def switch(home: Path, on: bool) -> str:
    marker = _folder(home) / DISABLED
    if on:
        marker.unlink(missing_ok=True)
    else:
        marker.touch()
    return f"native engine {'on' if on else 'off'} ({marker})"


def is_kept(engine_root: Path, home: Path) -> bool:
    """Whether the checked copy of this release's program is where the door starts it."""
    release = read_release(Path(engine_root) / "coordinator_core" / "native" / (target() or "-"))
    return _is_good(Path(home) / "native" / release.sha256, release)


def status(engine_root: Path, home: Path) -> str:
    folder = Path(engine_root) / "coordinator_core" / "native" / (target() or "-")
    if not (folder / "routes.txt").is_file():
        return "none in this release"
    release = read_release(folder)
    held = "installed" if is_kept(engine_root, home) else "not installed"
    state = "off" if (Path(home) / "native" / DISABLED).exists() else "on"
    routed = " ".join(release.routes + release.commands + (("the server",) if release.serves else ()))
    return f"{release.sha256[:12]} from {release.source[:12]}, {held}, {state}; routed: {routed}"


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", default="install", choices=("install", "on", "off", "status"))
    parser.add_argument("--engine-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--programs", metavar="DIR")
    args = parser.parse_args(argv)
    if args.programs is not None and args.action != "install":
        parser.error("--programs goes with install")
    home = settings_home()
    try:
        if args.action in ("on", "off"):
            print(switch(home, args.action == "on"))
            _change_server(args.engine_root, home, args.action == "on" and _is_native_server(args.engine_root, home))
        elif args.action == "status":
            print(status(args.engine_root, home))
        else:
            print(install(args.engine_root, home, args.programs))
    except (NativeEngineError, OSError) as exc:
        print(f"native engine not in use: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
