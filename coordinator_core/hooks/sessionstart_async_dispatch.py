"""coordinator_core.hooks.sessionstart_async_dispatch — SessionStart async
fan-in op: composes every ASYNC (registered `async: true`) leg this row's
own `writes:` footprint carries.

Arrival note (W4-C10, docs/plans/2026-09-18-doe-holds-no-scripts.md): ported
from coordinator-content-repo `coordinator/hooks/scripts/sessionstart-async-dispatch.py` —
folded originally for the identical reason its sync sibling
(`sessionstart_dispatch.py`) was: multiple `hooks.json` registrations sharing
one `python3` interpreter start. As with the sync dispatcher, the subprocess-
level fold (per-guard `importlib.util` import, byte-capture stdout/stderr
re-emission) has no analogue here — every composed leg is an already-
registered same-repo op, composed via direct handler import and CONCATENATE-
ALL aggregation. Async transport discards this op's returned context
regardless, but the aggregation is kept uniform with the sync dispatcher's
own shape (never a bare fire-and-forget loop) so a future transport change
that DOES surface async output needs no rewrite here.

COMPOSED HERE, in DoE's REGISTRY order, each paired with its pinned `sources`
set (all five of `startup`, `resume`, `clear`, `compact`, `fork`, except where
noted):
  - `session_start_repair_prepare_commit_msg_hook` (`startup` only)
  - `session_start_register_published_engine`
  - `sessionstart_ensure_http_forwarder`
  - `session_start_write_plugin_root_breadcrumb`
  - `prune_claude_temp` (`startup` only; stamp check, then a detached
    `ops/prune_claude_temp.py` spawn)
  - `klabauter_freshness` (`startup` only; fetch, guarded fast-forward, installer re-run)
  - `authoring_checkout_freshness` (`startup` only; fetch, lag report, safe ff-only)

SOURCE-GATING lives here, because the caller is an http entry on the union
matcher. The handler reads `payload["source"]`: a missing source runs no leg; a
non-empty source in no leg's set runs no leg and returns the unmatched-source
breadcrumb as context; otherwise each leg runs only when the source is in its
own set.

AGGREGATION CONTRACT: CONCATENATE-ALL, identical shape to the sync
dispatcher. Every leg is fully side-effect-driven (registry writes, a
forwarder ensure, a breadcrumb write) — none is expected to return
meaningful `additionalContext` under normal operation (async transport
discards it anyway), but a leg that DOES return context (e.g. the http-
forwarder-ensure disclosure path) is still folded in, never dropped.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C10
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable, Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.hooks.session_start_register_published_engine import (
    _handler as _session_start_register_published_engine_handler,
)
from coordinator_core.hooks.session_start_repair_prepare_commit_msg_hook import (
    _handler as _session_start_repair_prepare_commit_msg_hook_handler,
)
from coordinator_core.hooks.session_start_write_plugin_root_breadcrumb import (
    _handler as _session_start_write_plugin_root_breadcrumb_handler,
)
from coordinator_core.hooks.sessionstart_ensure_http_forwarder import (
    _handler as _sessionstart_ensure_http_forwarder_handler,
)
from coordinator_core.ipc import register_op
from coordinator_core.ops import prune_claude_temp, repo_byproduct_prune, retention_run
from coordinator_core.ops.ceremony.detached_spawn import spawn_detached


def _extract_context(result) -> "Optional[str]":
    if not isinstance(result, dict):
        return None
    hso = result.get("hookSpecificOutput")
    if not isinstance(hso, dict):
        return None
    text = hso.get("additionalContext")
    return text if isinstance(text, str) and text else None


_ALL_SOURCES = frozenset({"startup", "resume", "clear", "compact", "fork"})
_STARTUP_ONLY = frozenset({"startup"})


# Legs resolve through module globals at call time so tests can patch them.
_LEGS: "tuple[tuple[str, frozenset, Callable[[dict], object]], ...]" = (
    ("session_start_repair_prepare_commit_msg_hook", _STARTUP_ONLY,
     lambda p: _session_start_repair_prepare_commit_msg_hook_handler(p)),
    ("session_start_register_published_engine", _ALL_SOURCES,
     lambda p: _session_start_register_published_engine_handler(p)),
    ("sessionstart_ensure_http_forwarder", _ALL_SOURCES,
     lambda p: _sessionstart_ensure_http_forwarder_handler(p)),
    ("session_start_write_plugin_root_breadcrumb", _ALL_SOURCES,
     lambda p: _session_start_write_plugin_root_breadcrumb_handler(p)),
    ("prune_claude_temp", _STARTUP_ONLY,
     lambda p: _prune_claude_temp_leg(p)),
    ("retention_run", _STARTUP_ONLY,
     lambda p: _retention_run_leg(p)),
    ("repo_byproduct_prune", _STARTUP_ONLY,
     lambda p: _repo_byproduct_prune_leg(p)),
    ("klabauter_freshness", _STARTUP_ONLY,
     lambda p: _klabauter_freshness_leg(p)),
    ("authoring_checkout_freshness", _STARTUP_ONLY,
     lambda p: _authoring_checkout_freshness_leg(p)),
)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_PRUNER_SCRIPT = "coordinator_core/ops/prune_claude_temp.py"


def _prune_claude_temp_leg(payload_params: dict) -> None:
    """Stamp check only; spawns the detached pruner when the 24h throttle is due.
    Never raises."""
    try:
        payload = payload_params.get("payload") or {}
        repo_root = prune_claude_temp.find_repo_root(str(payload.get("cwd") or ""))
        if not prune_claude_temp.roots_due(repo_root=repo_root):
            return None
        args = [str(payload.get("session_id") or "")]
        if repo_root:
            args.append(repo_root)
        args += ["--trigger", "session-start:startup"]
        spawn_detached(str(_REPO_ROOT), _PRUNER_SCRIPT, args)
    except Exception:
        pass
    return None


def _retention_run_leg(payload_params: dict) -> None:
    """Stamp check only; spawns the detached retention run when due. Never raises."""
    try:
        retention_run.spawn_if_due(str(_REPO_ROOT))
    except Exception:
        pass
    return None


def _repo_byproduct_prune_leg(payload_params: dict) -> None:
    """Stamp check only; spawns the detached per-repo byproduct prune when due.
    Never raises."""
    try:
        payload = payload_params.get("payload") or {}
        repo_root = prune_claude_temp.find_repo_root(str(payload.get("cwd") or ""))
        if repo_root:
            repo_byproduct_prune.spawn_if_due(repo_root)
    except Exception:
        pass
    return None


def _klabauter_freshness_leg(payload_params: dict) -> "Optional[dict]":
    """Fetch, guarded fast-forward and installer re-run for the klabauter checkout (the
    async transport carries the remote round trip). Returns a SessionStart advisory only
    when a dirty or diverged tree newly surfaces. Never raises."""
    try:
        from coordinator_core.ops.fleet import klabauter_freshness

        text = klabauter_freshness.surfaced_advisory(klabauter_freshness.run_freshness())
        return context_only("SessionStart", text) if text else None
    except Exception:
        return None


def _authoring_checkout_freshness_leg(payload_params: dict) -> "Optional[dict]":
    """Fetch, report lag and fast-forward safe authoring day branches (the async transport
    carries the remote round trip). Returns the advisories joined, None when there are none.
    Never raises."""
    try:
        from coordinator_core.ops.fleet import authoring_checkout_freshness

        advisories = authoring_checkout_freshness.run(do_fetch=True).get("advisories") or []
        return context_only("SessionStart", "\n".join(advisories)) if advisories else None
    except Exception:
        return None


def _unmatched_source_breadcrumb(source: object) -> str:
    return (
        f"[sessionstart-async-dispatch] source={source!r} matches no guard in "
        "REGISTRY -- every guard skipped for this boot. If the harness added a "
        "source value, add it to the per-guard `sources` sets, not just the "
        "hooks.json matcher."
    )


@register_op("hooks.sessionstart_async_dispatch")
async def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    leg_params = {"payload": payload}

    source = payload.get("source")
    if not source:
        return no_advisory()
    if not isinstance(source, str) or not any(source in s for _, s, _ in _LEGS):
        return context_only("SessionStart", _unmatched_source_breadcrumb(source))

    texts: "list[str]" = []
    for _key, sources, leg_call in _LEGS:
        if source not in sources:
            continue
        try:
            result = await asyncio.to_thread(leg_call, leg_params)
        except Exception:
            continue
        text = _extract_context(result)
        if text:
            texts.append(text)

    if not texts:
        return no_advisory()
    return context_only("SessionStart", "\n".join(texts))
