"""A warm process started for a test or a benchmark ends with the process that started it.

The starter's cleanup never runs when it is killed, and a detached server then stays for good. The starter puts
`starter_env()` into the environment of what it starts; each warm entrypoint calls `end_with_starter()` first.
Pool workers follow their server on their own.
"""

from __future__ import annotations

import functools
import os

STARTER_ENV = "COORDINATOR_WARM_EXIT_WITH"


def starter_env() -> dict[str, str]:
    """The variable that ties a warm process to this one."""
    return {STARTER_ENV: _named(os.getpid())}


@functools.lru_cache(maxsize=1)
def _named(pid: int) -> str:
    from coordinator_core.ask_spool.record import pid_create_time

    return f"{pid}:{pid_create_time(pid)}"


def end_with_starter() -> None:
    """Exit now if the named starter is gone, else end this process when it goes. No variable, or this process itself: do nothing."""
    named = os.environ.get(STARTER_ENV)
    if not named or named == _named(os.getpid()):
        return
    from coordinator_core.warm.foreign_hook_child import watch_server

    pid, _, birth = named.partition(":")
    if not watch_server(int(pid), float(birth)):
        raise SystemExit(0)
