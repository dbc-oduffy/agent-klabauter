"""Recipients no notice reached lately, so that a repeating sender asks each of them seldom.

A session nothing binds is `GONE` at its first miss; one that is bound and does not answer (a codex app-server that is
down) is `WAIT` with a longer pause after each miss, and `GONE` after the last of `PAUSES_S`. `GONE` is asked again once
`ASK_AGAIN_S` has passed, and one that nothing bound as soon as something binds it.
In memory only: a restarted engine asks each recipient afresh.
external-constraint: every try at a codex session starts a `codex app-server proxy` process.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from coordinator_core.agent_pipe import bridge

WAIT = "wait"
GONE = "gone"
#: Seconds after the first, second and third miss of a session that is bound: a restart is over by then.
PAUSES_S = (1.0, 10.0, 60.0)
ASK_AGAIN_S = 3600.0

#: Seconds for which "still not bound" holds: the lookup reads the session registry, and one tick asks for many notices.
BOUND_CHECK_S = 1.0

_misses: dict = {}
_unbound_at: dict = {}
_lock = threading.Lock()


def state(target: str, now: Optional[float] = None) -> Optional[str]:
    """`WAIT` or `GONE` while `target` is not to be asked, else None."""
    with _lock:
        count, last, unbound = _misses.get(target, (0, 0.0, False))
    if unbound and _bound(target):
        return None
    age = (time.monotonic() if now is None else now) - last
    if count > len(PAUSES_S):
        return GONE if age < ASK_AGAIN_S else None
    return WAIT if count and age < PAUSES_S[count - 1] else None


def _bound(target: str) -> bool:
    now = time.monotonic()
    if now - _unbound_at.get(target, float("-inf")) < BOUND_CHECK_S:
        return False
    try:
        bound = bridge.binding_of(target) is not None
    except (OSError, ValueError, TypeError):
        bound = False
    if not bound:
        _unbound_at[target] = now
    return bound


def record(target: str, status: str, reason: Optional[str], now: Optional[float] = None) -> Optional[str]:
    """Note the outcome of one delivery to `target`; return its state after it (None once it was reached).

    A `refused` delivery is a routing rule, not an absent recipient, and changes nothing."""
    with _lock:
        if status == "refused":
            return None
        if status != "unroutable":
            _misses.pop(target, None)
            _unbound_at.pop(target, None)
            return None
        unbound = reason == bridge.NO_BINDING
        gone = len(PAUSES_S) + 1
        count = gone if unbound else min(gone, _misses.get(target, (0, 0.0, False))[0] + 1)
        _misses[target] = (count, time.monotonic() if now is None else now, unbound)
        return GONE if count == gone else WAIT


def reset() -> None:
    with _lock:
        _misses.clear()
        _unbound_at.clear()
