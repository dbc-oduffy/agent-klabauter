"""atomic_write_bytes sweeps dead temps by default and skips only that sweep on sweep=False."""

import inspect

from coordinator_core import atomic_replace
from coordinator_core.atomic_replace import atomic_write_bytes


def _count_sweeps(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(atomic_replace, "_sweep_dead_temps", lambda d: calls.append(d))
    return calls


def test_default_write_sweeps(tmp_path, monkeypatch):
    calls = _count_sweeps(monkeypatch)
    atomic_write_bytes(tmp_path / "a.txt", b"x")
    assert calls == [tmp_path]
    assert (tmp_path / "a.txt").read_bytes() == b"x"


def test_sweep_false_skips_only_the_sweep(tmp_path, monkeypatch):
    calls = _count_sweeps(monkeypatch)
    atomic_write_bytes(tmp_path / "a.txt", b"y", sweep=False)
    assert calls == []
    assert (tmp_path / "a.txt").read_bytes() == b"y"
    assert [p.name for p in tmp_path.iterdir()] == ["a.txt"]


def test_sweep_true_explicit_sweeps(tmp_path, monkeypatch):
    calls = _count_sweeps(monkeypatch)
    atomic_write_bytes(tmp_path / "a.txt", b"z", sweep=True)
    assert calls == [tmp_path]
    assert (tmp_path / "a.txt").read_bytes() == b"z"


def test_sweep_is_keyword_only():
    p = inspect.signature(atomic_write_bytes).parameters["sweep"]
    assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is True
