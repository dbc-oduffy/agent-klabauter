"""coordinator_core.hooks.session_start_thread_caps -- SessionStart advisory naming the command-local BLAS and Git thread caps.

Port of coordinator-content-repo `coordinator/hooks/scripts/session-start-thread-caps.py`. Advisory only: it
persists no cap, because engine descendant environment isolation is unproven.
"""

from __future__ import annotations

import os
from typing import Mapping

from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import context_only
from coordinator_core.ipc import register_op

THREAD_CAP_ENV_KEYS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
GIT_THREAD_KEYS = ("pack.threads", "index.threads", "grep.threads")
_CAP_KEY = "coordinator.resource.thread_cap"


def thread_cap() -> int:
    """`coordinator.resource.thread_cap` (env override, local registry, registry); default max(2, cpu_count // 4), floor 2."""
    from coordinator_core import machine_resolver

    default = max(2, (os.cpu_count() or 1) // 4)
    try:
        raw = machine_resolver.registry_value(_CAP_KEY, machine_resolver.merged_flat_registry())
        value = int(raw) if raw is not None else 0
    except (TypeError, ValueError, OSError):
        return default
    return max(2, value) if value > 0 else default


def render_context(cap: int, env_file_set: bool) -> str:
    """One line: thread caps are command-local and the spawn guard names the prefix at `cap`."""
    reason = (
        "engine descendant environment isolation is unproven"
        if env_file_set
        else "CLAUDE_ENV_FILE is unset"
    )
    return f"Thread caps are command-local ({reason}); the spawn guard names the prefix (cap {cap}) when one is missing."


@register_op("hooks.session_start_thread_caps")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    env = payload.get("env")
    env_file = (env.get("CLAUDE_ENV_FILE") if isinstance(env, Mapping) else None) or os.environ.get(
        "CLAUDE_ENV_FILE"
    )
    return context_only("SessionStart", render_context(thread_cap(), bool(env_file)))
