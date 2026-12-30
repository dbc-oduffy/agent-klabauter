"""Tests under `scripts/` never start a real install on the box they run on.

`cloud_setup.py` and its workers find the box's own checkouts and start installers
and history fetches against them, and the hook forwarder on its fixed port. A test that reaches one of
those spawns un-stubbed installs into live data, restarts the box's shared retrieval daemon or leaves a
forwarder behind, so the spawn is refused here and the test that asked for it fails, whether or not the
code under test swallowed the refusal.
"""

from __future__ import annotations

import os
import subprocess

import pytest

REFUSED_SPAWNS = (
    "rag_ue_retrieval_install",
    "rag_work_target_index",
    "agent-consumer-install",
    "ops.corpus.download",
    "engine_domain_status",
    "session-restart",
    "_plugin.py --cloud",
    "fetch --quiet --shallow-since",
    "fetch --quiet --unshallow",
    "http_hook_forwarder.py",
)


@pytest.fixture(autouse=True)
def refuse_real_install_spawns(monkeypatch):
    refused: list[str] = []
    real_popen = subprocess.Popen

    class _GuardedPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
            command = " ".join(os.fsdecode(arg) for arg in argv)
            if any(marker in command for marker in REFUSED_SPAWNS):
                refused.append(command)
                raise AssertionError(f"a test tried to start a real install: {command}")
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    yield refused
    assert not refused, "this test tried to start a real install; stub the spawn:\n  " + "\n  ".join(refused)
