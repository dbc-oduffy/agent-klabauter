"""Fixture bodies that keep a scripts/ suite from writing outside the checkout and tmp.

Shared by the root conftest and scripts/test_setup.py, so the guard applies however the suite is
collected (default, --confcutdir, --rootdir, --noconftest). Each function is a generator body for an
autouse fixture; the caller owns the fixture declaration.
"""
from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _unimatrix_test_home() -> object:
    spec = importlib.util.spec_from_file_location(
        "unimatrix_test_home", REPO_ROOT / "coordinator" / "bin" / "lib" / "unimatrix_test_home.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOME_MODULE = _unimatrix_test_home()


def real_home_tripwire(request) -> Iterator[None]:
    """Fail the test that leaves an ephemeral path in a real host-home file."""
    yield from _HOME_MODULE.real_home_tripwire(request)


def checkout_runtime_untrack_stub(request, *, always: bool = False) -> Iterator[None]:
    """Stop setup.main() untracking run records in the checkout and relaunching under the pin.

    Applies to a scripts/ test, or to every test when `always`.
    """
    if not always and "scripts" not in Path(str(request.node.path)).parts:
        yield
        return
    from coordinator_core.install import runtime_ignore_apply as _ria  # noqa: PLC0415

    real = _ria.apply_runtime_ignore

    def _guarded(repo_root, *args, **kwargs) -> object:
        if Path(repo_root).resolve() == REPO_ROOT:
            return _ria.ApplyResult((), (), "checkout under test")
        return real(repo_root, *args, **kwargs)

    # trap: the shared monkeypatch fixture reorders coordinator_core's env-quarantine teardown.
    mp = pytest.MonkeyPatch()
    mp.setattr(_ria, "apply_runtime_ignore", _guarded)
    # trap: without this, setup.main() relaunches itself under the provisioned pin, a child with no guard.
    mp.setenv("AGENT_KLABAUTER_SETUP_UNDER_PIN", "1")
    try:
        yield
    finally:
        mp.undo()


def isolate_settings_home(request, tmp_path_factory, *, repoint_home: bool = False) -> Iterator[None]:
    """Point the settings home at a private copy; `repoint_home` also moves HOME and USERPROFILE to tmp.

    Opt out with @pytest.mark.real_home. A coordinator_core test keeps its own quarantine.
    """
    if request.node.get_closest_marker("real_home"):
        yield
        return
    if "coordinator_core" in Path(str(request.node.path)).parts:
        mp = pytest.MonkeyPatch()
        mp.delenv("CLAUDE_CONFIG_DIR", raising=False)  # trap: its quarantine repoints HOME but not CLAUDE_CONFIG_DIR, which claude_dir() reads first
        mp.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
        mp.delenv("AGY_BRAIN_DIR", raising=False)
        try:
            yield
        finally:
            mp.undo()
        return
    mp = pytest.MonkeyPatch()
    try:
        # trap: the isolated home copies the live registry, so HOME moves only after that read.
        for iso in _HOME_MODULE.isolated_settings_home(tmp_path_factory):
            if repoint_home:
                home = tmp_path_factory.mktemp("home")
                mp.setenv("HOME", str(home))
                mp.setenv("USERPROFILE", str(home))
            yield
    finally:
        mp.undo()
