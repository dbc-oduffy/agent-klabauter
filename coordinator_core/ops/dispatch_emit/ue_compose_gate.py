"""Emit-time UE gate for ask compose: bakes the repo's own UE declaration into the review-signal map and the
inlined plan-blitz text, so a non-UE script carries no UE reviewer and a UE repo without the reviewer plugin
installed skips it with a flag instead of an unregistered agent call.
"""
from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit.agent_route import UE_STAFF_REVIEWER
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import (
    _plugin_name,
    installed_plugin_roots,
)

UE_SIGNAL_ID = "unreal"

_REVIEWER = re.escape(UE_STAFF_REVIEWER)
_QUOTED = rf"""['"]{_REVIEWER}['"]"""
_IS_UE_REPO_FN = re.compile(r"(function isUeRepo\(args\) \{)\n.*?\n\}", re.DOTALL)
_ROSTER_MEMBER = re.compile(rf"^[ \t]*{_QUOTED},[ \t]*\n", re.MULTILINE)
_CASE_LINE = re.compile(rf"^[ \t]*case {_QUOTED}:.*\n", re.MULTILINE)
_FALLBACK_AGENT = re.compile(rf"^(const UE_FALLBACK_AGENT = ){_QUOTED}", re.MULTILINE)


def installed_plugin_names() -> frozenset[str]:
    """Names of the plugins installed on this machine, from each root's `plugin.json` (directory name otherwise)."""
    return frozenset(_plugin_name(root) for root in installed_plugin_roots())


def _plugin_of(selects: str) -> str:
    return selects.partition(":")[0]


def _is_ue_entry(signal: str, selects: str) -> bool:
    return signal == UE_SIGNAL_ID or selects == UE_STAFF_REVIEWER


def _skip_flag(agent: str) -> str:
    return f"UE reviewer {agent} not installed; skipped"


def gate_signal_selects(
    selects: dict[str, str], *, ue_repo: bool, installed: frozenset[str]
) -> tuple[dict[str, str], list[str]]:
    """`selects` without its UE reviewer entries, plus one flag per UE entry a UE repo skips for a missing plugin.

    A non-UE repo drops every UE entry silently; a UE repo keeps an entry whose plugin is in `installed`.
    """
    kept: dict[str, str] = {}
    flags: list[str] = []
    for signal, agent in selects.items():
        if not _is_ue_entry(signal, agent):
            kept[signal] = agent
        elif ue_repo and _plugin_of(agent) in installed:
            kept[signal] = agent
        elif ue_repo:
            flags.append(_skip_flag(agent))
    return kept, flags


def gate_blitz_text(text: str, *, ue_repo: bool, installed: frozenset[str]) -> tuple[str, list[str]]:
    """Inlined plan-blitz `text` with the UE reviewer stripped and `isUeRepo` baked to the emit-time answer.

    A UE repo with the reviewer plugin installed gets `text` back unchanged. Otherwise the roster member, its
    `reviewerCall` case and the `UE_FALLBACK_AGENT` value are removed; a non-UE repo also bakes `isUeRepo` to
    `false`, a UE repo to `true` with a skip flag. Any `game-dev:` left after the strip raises AskComposeRefused.
    """
    if ue_repo and _plugin_of(UE_STAFF_REVIEWER) in installed:
        return text, []
    from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused

    baked = "true" if ue_repo else "false"
    out = _IS_UE_REPO_FN.sub(lambda m: f"{m.group(1)}\n  return {baked}\n}}", text)
    out = _ROSTER_MEMBER.sub("", out)
    out = _CASE_LINE.sub("", out)
    out = _FALLBACK_AGENT.sub(lambda m: f"{m.group(1)}null", out)
    for number, line in enumerate(out.splitlines(), 1):
        if f"{_plugin_of(UE_STAFF_REVIEWER)}:" in line:
            raise AskComposeRefused(
                f"plan-blitz text still names a {_plugin_of(UE_STAFF_REVIEWER)}: agent after the UE gate, line {number}: {line.strip()}"
            )
    return out, ([_skip_flag(UE_STAFF_REVIEWER)] if ue_repo else [])
