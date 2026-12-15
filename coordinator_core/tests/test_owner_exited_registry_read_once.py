"""Inside one call_io_scope, `_owner_exited` reads the session registry once however many runs it checks
(Mac EM measurement: 61,070 registry reads and 6.4s on one own_delta_detail call before, 197 and 1.12s after)."""

from __future__ import annotations

import time

from coordinator_core import warp_live
from coordinator_core.git.call_io_scope import call_io_scope
from coordinator_core.group_em import session_registry


def test_registry_rows_read_once_per_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(session_registry, "registry_dir", lambda: tmp_path)
    calls = []
    row = session_registry.RegistryRow("s1", "n", 4242, str(tmp_path), "")
    monkeypatch.setattr(session_registry, "read_rows", lambda d=None: calls.append(d) or [row])
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    with call_io_scope():
        for _ in range(50):
            assert warp_live._owner_exited("s1", time.time()) is True
            assert warp_live._owner_exited("other", time.time() - 10_000) is True
    assert len(calls) == 1


def test_outside_a_scope_each_call_reads_fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(session_registry, "registry_dir", lambda: tmp_path)
    calls = []
    monkeypatch.setattr(session_registry, "read_rows", lambda d=None: calls.append(d) or [])
    warp_live._owner_exited("s1", None)
    warp_live._owner_exited("s1", None)
    assert len(calls) == 2
