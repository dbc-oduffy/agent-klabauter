"""After a full uninstall no registry names the engine; the stamped clone the trampoline runs from still runs the check."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SUT = Path(__file__).resolve().parent.parent / "check-install-singularity.py"


@pytest.fixture
def tramp():
    spec = importlib.util.spec_from_file_location("_cis_tramp", _SUT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unresolved():
    raise RuntimeError("cannot resolve the engine root")


def _clone(tmp_path: Path, stamp: str | None) -> Path:
    lib = tmp_path / "clone" / "coordinator" / "lib"
    lib.mkdir(parents=True)
    (tmp_path / "clone" / "coordinator_core").mkdir()
    if stamp is not None:
        (tmp_path / "clone" / "coordinator_core" / "_engine_stamp").write_text(stamp, encoding="utf-8")
    return lib / "check-install-singularity.py"


def test_stamped_clone_is_its_own_root(tramp, tmp_path, monkeypatch):
    monkeypatch.setattr(tramp, "__file__", str(_clone(tmp_path, "sha:abc\n")))
    assert tramp._stamped_self_root() == str(tmp_path / "clone")


def test_unstamped_tree_is_never_a_root(tramp, tmp_path, monkeypatch):
    monkeypatch.setattr(tramp, "__file__", str(_clone(tmp_path, None)))
    assert tramp._stamped_self_root() is None


def test_unresolved_engine_runs_the_check_from_the_stamped_clone(tramp, monkeypatch):
    monkeypatch.setattr(tramp, "require_dispatch_engine_on_path", _unresolved)
    monkeypatch.setattr(tramp, "_stamped_self_root", lambda: str(_SUT.parents[2]))
    assert callable(tramp._import_main())


def test_unresolved_engine_without_a_stamp_still_fails(tramp, monkeypatch):
    monkeypatch.setattr(tramp, "require_dispatch_engine_on_path", _unresolved)
    monkeypatch.setattr(tramp, "_stamped_self_root", lambda: None)
    with pytest.raises(RuntimeError):
        tramp._import_main()
