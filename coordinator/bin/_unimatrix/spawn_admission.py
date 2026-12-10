"""Admit-before-spawn for the unimatrix launchers: the engine's chokepoint when importable, an advisory admit when not.

Inert on import: the engine is loaded on the first call. A launcher whose engine cannot be loaded admits and says
so in the reason; it never refuses for want of the guard itself.
"""
from __future__ import annotations

import sys
from types import ModuleType
from typing import NamedTuple


class Admission(NamedTuple):
    """Verdict of `admit_before_spawn`; `reason` is one path-free line fit to print."""

    admitted: bool
    reason: str
    key: str
    peak_gib: float


def _engine() -> "ModuleType | None":
    """`coordinator_core.bash_guards._heavy_command_class`, putting the engine root on sys.path when needed; None when it cannot load."""
    import importlib

    module = "coordinator_core.bash_guards._heavy_command_class"
    try:
        return importlib.import_module(module)
    except ImportError:
        pass
    try:
        from _unimatrix.hook_roots import hook_engine_root

        root = str(hook_engine_root(__file__))
        if root not in sys.path:
            sys.path.insert(0, root)
        return importlib.import_module(module)
    except Exception:
        return None


def admit_before_spawn(key: str, default_peak_gib: float) -> Admission:
    """The engine's `admit_before_spawn(key, default_peak_gib)` verdict; advisory-admit when the engine is unavailable or raises."""
    engine = _engine()
    if engine is None:
        return Admission(True, "ADMIT %s: advisory, engine admission unavailable" % key, key, float(default_peak_gib))
    try:
        verdict = engine.admit_before_spawn(key, default_peak_gib)
    except Exception as exc:
        return Admission(True, "ADMIT %s: advisory, admission raised %s" % (key, type(exc).__name__), key,
                         float(default_peak_gib))
    return Admission(bool(verdict.admitted), str(verdict.reason), key, float(verdict.peak_gib))


def _pid(child: object) -> "int | None":
    """`child` when it is a pid, else its `.pid` when that is an int."""
    pid = child if isinstance(child, int) else getattr(child, "pid", None)
    return pid if isinstance(pid, int) else None


def register_spawn(admission: Admission, child: object) -> None:
    """Reserve the admitted peak for `child` (a pid or a process object) until `release_spawn`; never raises."""
    engine, pid = _engine(), _pid(child)
    if engine is not None and pid is not None:
        try:
            engine.register_spawn(admission.key, admission.peak_gib, pid)
        except Exception:
            pass


def release_spawn(admission: Admission, child: object) -> None:
    """Free the reservation `register_spawn` took for `child`; never raises."""
    engine, pid = _engine(), _pid(child)
    if engine is not None and pid is not None:
        try:
            engine.release_spawn(admission.key, pid)
        except Exception:
            pass
