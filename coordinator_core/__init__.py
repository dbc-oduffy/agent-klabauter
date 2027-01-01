"""
coordinator_core — In-process command-type coordinator engine.

Purpose: JSON-RPC 2.0 op-registry + dispatch surface for the coordinator plugin.
Replaces the per-hook/per-gate spawn swarm with direct in-process dispatch — callers
invoke coordinator_core.invoke to route ops without a resident daemon or socket.

Resident-daemon transport (UDS server, start_server) retired by DR-215.
Command-type dispatch: see coordinator_core.invoke.__main__

Spec backlink: pln-pcore-03-beachhead-coordinator-core-fecdbb
DR-215:        docs/decisions/DR-215-coordinator-core-command-type-execution-model.md

Negative-spec:
    - This package is stdlib-only on the hot path (asyncio, json, hashlib,
      subprocess for git). No third-party deps on the dispatch layer.
    - The service is a query-and-compute surface only. It MUST NOT write coordinator
      substrate (handoffs, review-trail, commits). Writers remain the EM/agent's job.
"""

from __future__ import annotations

import importlib
import os as _os


def _hide_child_consoles() -> None:
    """Windows: every child any agent-klabauter process spawns opens no console window and raises
    no AppStarting cursor, unless the call asks for its own console.

    Root of the PM-visible pointer flicker: Python's default spawn shows both, and the box
    runs thousands of bare git/python spawns a minute. Defaulting it here covers every
    engine process, CLI, hook body and test without touching each call site. Trap: a
    caller that passes its own `startupinfo` or CREATE_NEW_CONSOLE / DETACHED_PROCESS keeps it.

    Invariant: a spawner that owns a console adds neither CREATE_NO_WINDOW nor SW_HIDE. Its
    child inherits that console and opens no window anyway, and CREATE_NO_WINDOW there moves
    the child onto a hidden console of its own: an interactive TUI (agy, grok) launched by a
    coordinator python draws to nothing. Only the feedback cursor is suppressed.

    Leaf git: a windowless spawner's allowlisted plumbing call (`_is_leaf_git_spawn`) gets
    DETACHED_PROCESS instead, because CREATE_NO_WINDOW still allocates a conhost per child. Console
    inheritance (below) takes precedence over it; otherwise it
    replaces a caller-supplied CREATE_NO_WINDOW too, and needs stdout and stderr captured.

    Hidden console: a spawner attached to a console with no window lets a waited, captured child
    (`_is_waited_captured`) inherit it, dropping CREATE_NO_WINDOW. CREATE_NEW_PROCESS_GROUP keeps
    that console's Ctrl+C from the child, as before. Every other call keeps its flags: a child
    that outlives its spawner must not end when the console closes. A process marked by
    `keep_console_private`, and everything started under it, never shares: a child on a shared
    console can signal every process there."""
    import sys

    if sys.platform != "win32":
        return
    import subprocess

    real_init = subprocess.Popen.__init__
    if getattr(real_init, "_hides_consoles", False):
        return
    own_console = subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS

    keeps = own_console | subprocess.CREATE_NEW_PROCESS_GROUP | 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    waiters = (subprocess.run.__code__, subprocess.call.__code__)

    def init(self, *args, **kwargs) -> None:
        frame = sys._getframe(1)
        while frame.f_back is not None and frame.f_locals.get("self") is self:
            frame = frame.f_back  # another Popen.__init__ wrapper
        caller = frame.f_code
        flags = kwargs.get("creationflags", 0) or 0
        if not flags & own_console:
            windowless = not _spawner_has_console()
            inherits = (
                windowless and not flags & keeps and caller in waiters
                and _is_waited_captured(args, kwargs) and _spawner_on_console()
            )
            if inherits:
                kwargs["creationflags"] = (flags & ~subprocess.CREATE_NO_WINDOW) | subprocess.CREATE_NEW_PROCESS_GROUP
            elif windowless:
                if _is_leaf_git_spawn(args, kwargs):
                    kwargs["creationflags"] = (flags & ~subprocess.CREATE_NO_WINDOW) | subprocess.DETACHED_PROCESS
                else:
                    kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
            if kwargs.get("startupinfo") is None:
                info = subprocess.STARTUPINFO()
                info.dwFlags |= 0x80  # STARTF_FORCEOFFFEEDBACK
                if windowless:
                    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    info.wShowWindow = 0  # SW_HIDE
                kwargs["startupinfo"] = info
        real_init(self, *args, **kwargs)

    init._hides_consoles = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = init  # type: ignore[method-assign]


_LEAF_GIT_VERBS = frozenset(
    {"rev-parse", "cat-file", "ls-files", "for-each-ref", "show-ref", "config", "merge-base",
     "hash-object", "ls-tree", "rev-list"}
)
_LEAF_GIT_SAFE_OPTIONS = frozenset({"--no-pager", "--no-optional-locks", "--literal-pathspecs"})
_LEAF_GIT_COMMAND_KEY_PARTS = ("fsmonitor", "textconv", "external", "pager", "editor", "command", "helper",
                               "hookspath", "askpass", "alias.", "program", "exec", "driver", "filter")


def _is_leaf_git_spawn(args, kwargs) -> bool:
    """True when this Popen is a leaf git plumbing call that starts no console child, captures
    stdout and stderr, and so needs no conhost at all (DETACHED_PROCESS). Anything uncertain is
    False and keeps CREATE_NO_WINDOW: a DETACHED parent's console child opens a fresh visible one,
    and an inherited std handle would have no console to write to."""
    try:
        argv = kwargs.get("args", args[0] if args else None)
        if kwargs.get("shell") or not isinstance(argv, (list, tuple)) or not argv:
            return False
        if kwargs.get("stdout") is None or kwargs.get("stderr") is None:
            return False
        parts = [_os.fspath(a) for a in argv]
        if _os.path.basename(parts[0]).lower() not in ("git", "git.exe"):
            return False
        i = 1
        while i < len(parts):
            tok = parts[i]
            if tok == "-C":
                i += 2
            elif tok == "-c":
                key = parts[i + 1].split("=", 1)[0].lower() if i + 1 < len(parts) else "?"
                if any(p in key for p in _LEAF_GIT_COMMAND_KEY_PARTS):
                    return False
                i += 2
            elif tok in _LEAF_GIT_SAFE_OPTIONS or tok.startswith(("--git-dir=", "--work-tree=")):
                i += 1
            else:
                break
        if i >= len(parts) or parts[i] not in _LEAF_GIT_VERBS:
            return False
        if parts[i] == "config":
            return any(t.startswith("--get") for t in parts[i + 1:])
        return True
    except Exception:  # noqa: BLE001 - classification must never break a spawn
        return False


def _is_waited_captured(args, kwargs) -> bool:
    """True for a `subprocess.run`/`call` child whose stdout and stderr the caller redirects. An
    uncaptured child would write to the console it inherits, so it keeps its own."""
    return (
        len(args) <= 1
        and kwargs.get("stdout") is not None
        and kwargs.get("stderr") is not None
    )


_CONSOLE_PRIVATE_ENV = "COORDINATOR_CONSOLE_PRIVATE"
_console_private = bool(_os.environ.get(_CONSOLE_PRIVATE_ENV))
_console_process_list = None


def keep_console_private() -> None:
    """Stop this process, and every process started under it, from sharing its console with a
    child. The warm server calls it: a console control event reaches every process on a console."""
    global _console_private
    _console_private = True
    _os.environ[_CONSOLE_PRIVATE_ENV] = "1"


def _spawner_on_console() -> bool:
    """Is this process attached to a console, hidden ones included, that a child may share?"""
    global _console_process_list
    if _console_private:
        return False
    if _console_process_list is None:
        import ctypes

        _console_process_list = (ctypes.windll.kernel32.GetConsoleProcessList, (ctypes.c_uint32 * 1)())  # type: ignore[attr-defined]
    query, buffer = _console_process_list
    return query(buffer, 1) > 0


_get_console_window = None


def _spawner_has_console() -> bool:
    """Is this process attached to a visible console? Read per spawn: AllocConsole/FreeConsole
    can change it. ctypes loads on the first spawn, never at import (hook import budget)."""
    global _get_console_window
    if _get_console_window is None:
        import ctypes

        _get_console_window = ctypes.windll.kernel32.GetConsoleWindow  # type: ignore[attr-defined]
    return bool(_get_console_window())


_hide_child_consoles()

# Hold this import out of a publish swap window at its own engine root. Must never raise.
try:
    from coordinator_core import _engine_landing

    _engine_root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    _engine_landing.wait_until_clear(_engine_root)
except Exception:  # noqa: BLE001 - the gate must not become a new way to fail every hook
    pass


class _MovedTreeFinder:
    """meta_path[0] finder: raises EngineMoved for a coordinator_core.* load from a moved tree; never loads."""

    def __init__(self, engine_root: str, landing) -> None:
        self._engine_root = engine_root
        self._landing = landing

    def find_spec(self, fullname, path=None, target=None) -> None:
        if not fullname.startswith("coordinator_core."):
            return None
        try:
            moved = self._landing.tree_moved_since_import(self._engine_root)
        except Exception:  # noqa: BLE001
            return None
        if moved:
            raise self._landing.EngineMoved(f"engine landed mid-process at {self._engine_root}; rerun")
        return None


try:
    import sys as _sys

    _engine_landing.record_import_identity(_engine_root)
    _sys.meta_path.insert(0, _MovedTreeFinder(_engine_root, _engine_landing))
except Exception:  # noqa: BLE001 - same fail-open contract as the gate above
    pass

_ENGINE_SITE_DIR_NAME = "engine-site"
# invariant: the two names of `_settings_home`; test_engine_site_check_knows_every_settings_home pins them.
_SETTINGS_DIR_NAMES = (".agent-coordinator-settings", ".coordinator-claude-settings")


def _no_engine_site_anywhere() -> bool:
    """True when no folder that `settings_home()` can answer holds an engine-site.

    Most processes import this package without needing the settings home; two or three stats here spare them
    `_settings_home` and the pathlib, dataclasses and re it loads.
    """
    base = (
        _os.environ.get("CLAUDE_HOME")
        or (_os.environ.get("USERPROFILE") if _os.name == "nt" else None)
        or _os.path.expanduser("~")
    )
    homes = [_os.path.join(base, name) for name in _SETTINGS_DIR_NAMES]
    override = _os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override:
        homes.append(override)
    return not any(_os.path.isdir(_os.path.join(home, _ENGINE_SITE_DIR_NAME)) for home in homes)


def _prepend_engine_site() -> None:
    # Historic name: engine-site is appended last (engine_interpreter.append_site).
    try:
        if "coordinator_core._settings_home" not in _sys.modules and _no_engine_site_anywhere():
            return
        from coordinator_core._settings_home import settings_home

        home = settings_home()
        if (home / _ENGINE_SITE_DIR_NAME).is_dir():
            from coordinator_core.install import engine_interpreter

            engine_interpreter.append_site(home)
    except Exception:
        return


_prepend_engine_site()

# Op-scope parity surface — re-exported for cross-repo contract consumers (e.g. DoE shim).
# DR § AC-1b: importable as `from coordinator_core import OP_KEY_SCOPE, WORKTREE_SCOPED_OPS`.
# Sourced from the dependency-free op_scopes module (not coordinator_core.ipc) so that
# `import coordinator_core` does not transitively pull in ipc.py's top-level `import asyncio` —
# see coordinator_core/op_scopes.py module docstring for the full rationale. ipc.py still
# re-exports the same names for existing `from coordinator_core.ipc import ...` call sites.
# Kept EAGER (unlike the two lazy re-export groups below): ~0.1ms, dependency-free, and
# deliberately not worth the __getattr__ indirection.
from coordinator_core.op_scopes import OP_KEY_SCOPE, WORKTREE_SCOPED_OPS  # noqa: F401

__all__ = [
    "compute_stamp",
    "OP_KEY_SCOPE",
    "read_revalidated",
    "read_token",
    "read_token_ro",
    "WORKTREE_SCOPED_OPS",
]


_LAZY_REEXPORTS = {
    "compute_stamp": "coordinator_core.cache",
    "read_revalidated": "coordinator_core.cache",
    "read_token": "coordinator_core.authz.token",
    "read_token_ro": "coordinator_core.authz.token",
}


def __getattr__(name: str):
    if name == "logger":
        import logging

        value = logging.getLogger(__name__)
        globals()[name] = value
        return value
    module_path = _LAZY_REEXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_path)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

