"""hooks.userpromptexpansion_dispatch: UserPromptExpansion fan-in over the four typed-verb legs; per-leg fail-open.

The dispatcher only joins what each leg returns; a leg's own text is its row's to keep thin.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, FrozenSet, List, Optional, Tuple

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.ipc import register_op

_INTERNAL_DEADLINE_SECONDS = 40.0


@dataclass(frozen=True)
class UpeLeg:
    leg_id: str
    module: str
    verbs_attrs: Tuple[str, ...]


REGISTRY: Tuple[UpeLeg, ...] = (
    UpeLeg("pickup-autofire", "coordinator_core.hooks.pickup_autofire",
           ("_PICKUP_COMMAND_NAMES", "_BATON_GRAB_COMMAND_NAMES")),
    UpeLeg("mise-autofire", "coordinator_core.hooks.mise_autofire", ("_MISE_COMMAND_NAMES",)),
    UpeLeg("handoff-segment-inject", "coordinator_core.hooks.handoff_segment_inject",
           ("_HANDOFF_COMMAND_NAMES",)),
    UpeLeg("group-em-autofire", "coordinator_core.hooks.group_em_autofire",
           ("_GROUP_EM_COMMAND_NAMES",)),
)


def _normalize_command_name(name: Any) -> str:
    if not isinstance(name, str):
        return ""
    return name.lstrip("/").rsplit(":", 1)[-1]


def _leg_verbs(leg: UpeLeg) -> FrozenSet[str]:
    mod = importlib.import_module(leg.module)
    verbs: set = set()
    for attr in leg.verbs_attrs:
        verbs |= set(getattr(mod, attr))
    return frozenset(verbs)


def _run_leg(leg: UpeLeg, payload: dict) -> Optional[str]:
    mod = importlib.import_module(leg.module)
    raw = mod.compute_context(payload)
    if not raw or not raw.strip():
        return None
    return raw.strip()


def _run_legs(matched: List[UpeLeg], payload: dict) -> Tuple[dict, List[str]]:
    results: dict = {}
    failed: List[str] = []

    if len(matched) == 1:
        leg = matched[0]
        try:
            results[leg.leg_id] = _run_leg(leg, payload)
        except Exception:
            failed.append(leg.leg_id)
        return results, failed

    def _runner(leg: UpeLeg) -> None:
        try:
            results[leg.leg_id] = _run_leg(leg, payload)
        except BaseException:
            failed.append(leg.leg_id)

    threads = [
        (leg, threading.Thread(target=_runner, args=(leg,), name="upe-leg-" + leg.leg_id, daemon=True))
        for leg in matched
    ]
    for _leg, thread in threads:
        thread.start()
    deadline = time.monotonic() + _INTERNAL_DEADLINE_SECONDS
    for _leg, thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))

    skipped = list(failed)
    for leg, thread in threads:
        if thread.is_alive():
            skipped.append(leg.leg_id + " (past internal deadline)")
    return results, skipped


@register_op("hooks.userpromptexpansion_dispatch")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    verb = _normalize_command_name(payload.get("command_name"))
    try:
        matched = [leg for leg in REGISTRY if verb in _leg_verbs(leg)]
    except Exception:
        return no_advisory()
    if not matched:
        return no_advisory()

    results, skipped = _run_legs(matched, payload)
    if skipped:
        try:
            sys.stderr.write(
                "[userpromptexpansion-dispatch] leg(s) skipped (fail-open for those only): "
                + ", ".join(skipped) + "\n"
            )
        except Exception:
            pass

    parts = [results[leg.leg_id] for leg in matched if results.get(leg.leg_id)]
    if not parts:
        return no_advisory()
    return context_only("UserPromptExpansion", "\n\n".join(parts))
