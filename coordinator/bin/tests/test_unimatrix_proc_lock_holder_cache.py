"""Windows lock-holder cache: a held lock is reused long, an unheld one briefly, a dead holder never."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _unimatrix import proc  # noqa: E402

pytestmark = [pytest.mark.complete]


@pytest.fixture
def probe(monkeypatch):
    calls = []
    answers = {}
    clock = [1000.0]
    monkeypatch.setattr(proc.sys, "platform", "win32")
    monkeypatch.setattr(proc, "_WIN_HOLDERS", {})
    monkeypatch.setattr(proc.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(proc, "_win_lock_holder_pids", lambda path: calls.append(path) or list(answers[path]))
    monkeypatch.setattr(proc, "pid_alive", lambda pid: pid != 99)
    return calls, answers, clock


def test_a_held_lock_is_probed_once_across_mirror_ticks(probe):
    calls, answers, clock = probe
    answers["a.lock"] = [7]
    for _ in range(5):
        assert proc.lock_holders_by_path(["a.lock"]) == {"a.lock": [7]}
        clock[0] += 30
    assert calls == ["a.lock"]


def test_an_unheld_lock_is_reprobed_after_the_short_ttl(probe):
    calls, answers, clock = probe
    answers["b.lock"] = []
    proc.lock_holders_by_path(["b.lock"])
    clock[0] += proc._WIN_HOLDERS_TTL_S + 1
    answers["b.lock"] = [8]
    assert proc.lock_holders_by_path(["b.lock"]) == {"b.lock": [8]}
    assert calls == ["b.lock", "b.lock"]


def test_a_dead_holder_is_reprobed_at_once(probe):
    calls, answers, clock = probe
    answers["c.lock"] = [99]
    proc.lock_holders_by_path(["c.lock"])
    clock[0] += 1
    answers["c.lock"] = []
    assert proc.lock_holders_by_path(["c.lock"]) == {"c.lock": []}
    assert calls == ["c.lock", "c.lock"]
