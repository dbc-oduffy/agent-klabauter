"""spawn_admission: engine verdict pass-through, advisory admit when the engine is unavailable or raises, and non-raising register/release."""

import sys
from pathlib import Path
from types import SimpleNamespace

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import spawn_admission as sa  # noqa: E402


class FakeEngine:
    def __init__(self, verdict=None, raises=None):
        self.verdict = verdict
        self.raises = raises
        self.calls = []

    def admit_before_spawn(self, key, peak):
        self.calls.append(("admit", key, peak))
        if self.raises:
            raise self.raises
        return self.verdict

    def register_spawn(self, key, peak, pid):
        self.calls.append(("register", key, peak, pid))
        if self.raises:
            raise self.raises

    def release_spawn(self, key, pid):
        self.calls.append(("release", key, pid))
        if self.raises:
            raise self.raises


def _use(monkeypatch, engine):
    monkeypatch.setattr(sa, "_engine", lambda: engine)


def test_engine_refusal_passes_through(monkeypatch):
    eng = FakeEngine(SimpleNamespace(admitted=False, reason="HOLD box busy", peak_gib=2.5))
    _use(monkeypatch, eng)
    adm = sa.admit_before_spawn("k", 1.0)
    assert adm == sa.Admission(False, "HOLD box busy", "k", 2.5)
    assert eng.calls == [("admit", "k", 1.0)]


def test_engine_admit_passes_through(monkeypatch):
    _use(monkeypatch, FakeEngine(SimpleNamespace(admitted=True, reason="ADMIT k", peak_gib=1.5)))
    adm = sa.admit_before_spawn("k", 1.0)
    assert adm.admitted is True and adm.reason == "ADMIT k" and adm.peak_gib == 1.5


def test_engine_unavailable_admits_advisory(monkeypatch):
    _use(monkeypatch, None)
    adm = sa.admit_before_spawn("k", 3)
    assert adm.admitted is True
    assert "advisory" in adm.reason and adm.key == "k" and adm.peak_gib == 3.0


def test_engine_raising_admits_advisory(monkeypatch):
    _use(monkeypatch, FakeEngine(raises=RuntimeError("boom")))
    adm = sa.admit_before_spawn("k", 2.0)
    assert adm.admitted is True
    assert "advisory" in adm.reason and "RuntimeError" in adm.reason and adm.peak_gib == 2.0


def test_register_and_release_forward_pid_and_object(monkeypatch):
    eng = FakeEngine()
    _use(monkeypatch, eng)
    adm = sa.Admission(True, "ok", "k", 1.5)
    sa.register_spawn(adm, 42)
    sa.release_spawn(adm, SimpleNamespace(pid=43))
    assert eng.calls == [("register", "k", 1.5, 42), ("release", "k", 43)]


def test_register_release_skip_without_pid_or_engine(monkeypatch):
    eng = FakeEngine()
    _use(monkeypatch, eng)
    adm = sa.Admission(True, "ok", "k", 1.0)
    sa.register_spawn(adm, SimpleNamespace(pid=None))
    sa.release_spawn(adm, "not-a-pid")
    assert eng.calls == []
    _use(monkeypatch, None)
    sa.register_spawn(adm, 1)
    sa.release_spawn(adm, 1)


def test_register_release_never_raise(monkeypatch):
    _use(monkeypatch, FakeEngine(raises=OSError("disk")))
    adm = sa.Admission(True, "ok", "k", 1.0)
    sa.register_spawn(adm, 7)
    sa.release_spawn(adm, 7)


def test_engine_loader_returns_none_when_unloadable(monkeypatch):
    import importlib

    def fail(name, *a, **k):
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", fail)
    assert sa._engine() is None
