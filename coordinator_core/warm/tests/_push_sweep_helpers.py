"""Runs a cadence sweep's push job to its end, in process, for tests that assert what reached the remote."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.warm import push_background, push_cadence


def sweep_and_finish(root: Path) -> str:
    """One launching sweep, its job run inline, then the sweep that reads the job's result."""

    def _run_inline(*_args, **_kwargs) -> bool:
        push_background.run_job(root)
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(detached_spawn, "spawn_detached", _run_inline)
        launched = push_cadence._sweep_one(root)
        assert launched == "in_flight", launched
        return push_cadence._sweep_one(root)
