"""Deadline-free wait for an agent turn: ends on a reply or on proof the worker process is gone."""
from __future__ import annotations

import asyncio

from _unimatrix.proc import pid_alive

__all__ = ["await_until_dead", "pid_alive"]


async def await_until_dead(check_ready, is_alive, interval=1.0) -> object:
    """Return `check_ready()` once truthy; after `is_alive()` is False return one final `check_ready()` or None.

    No timeout parameter: the only end besides a reply is the worker's death.
    """
    while True:
        value = check_ready()
        if value:
            return value
        if not is_alive():
            return check_ready() or None
        await asyncio.sleep(interval)
