"""Whether a text asks for the live state of a named machine, which no document, source or web index can answer.

Pure text matching: no path, shell or machine name is read or written here.
"""
from __future__ import annotations

import re
from typing import Final

LIVE_HOST_TARGET: Final = "live-host"
LIVE_HOST_REASON: Final = "the evidence is the live state of a machine, which no web, repo or Unreal source holds"
LIVE_HOST_REMEDY: Final = (
    "have a worker run read-only commands on the machine: sizing-assemble --amend-route <sizing> --route <build route> "
    "drops the research block"
)

_MACHINE_NOUN = r"(?:box|machine|host|server|workstation|laptop|desktop|pc|node|vm|runner|rig)"
# "on the Gipsy box", "on this machine", "on alice's workstation"; never "on a Windows machine" or "on desktop", a kind of machine.
_MACHINE = re.compile(
    rf"\b(?:on|from|of|in|at)\s+(?:(?:the|this|that|our|my)\s+(?:[\w.-]+(?:'s)?\s+){{0,2}}|[\w.-]+'s\s+(?:[\w.-]+\s+)?){_MACHINE_NOUN}\b",
    re.IGNORECASE,
)
_LIVE_STATE = re.compile(
    r"\b(?:inventory|installed|running|currently|right now|pids?|process ids?|listening|uptime|free disk)\b",
    re.IGNORECASE,
)
_HOW_IT_WORKS = re.compile(r"\b(?:how|why)\s+(?:does|do|is|are|to|can|should)\b", re.IGNORECASE)


def is_live_host_text(text: object) -> bool:
    """True when `text` names a particular machine and asks for live state on it (what is installed, running, or its process ids).

    A kind of machine ("on a Windows machine") names none and is False; so is a "how" or "why" text
    unless it asks for an inventory or what is installed, since that answer is in documents.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    if not _MACHINE.search(text):
        return False
    signals = {m.group(0).lower() for m in _LIVE_STATE.finditer(text)}
    if not signals:
        return False
    return bool(signals & {"inventory", "installed"}) or not _HOW_IT_WORKS.search(text)
