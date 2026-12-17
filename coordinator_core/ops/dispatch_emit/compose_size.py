"""Byte attribution for a composed ask script: ranked component sizes and the cap-refusal text naming the largest."""

from __future__ import annotations

import re
from typing import Mapping, Sequence

# The headroom every composed ask arm is pinned to; the runner cap itself stays `emit._WORKFLOW_SCRIPT_BYTE_CAP`.
ASK_SCRIPT_CEILING_BYTES = int(0.90 * 524288)


def component_sizes(parts: Mapping[str, str]) -> list[tuple[str, int]]:
    """`(name, utf-8 byte count)` per part, largest first; ties keep name order."""
    return sorted(((name, len(text.encode("utf-8"))) for name, text in parts.items()), key=lambda p: (-p[1], p[0]))


WRITES_COMPONENT_NAME = "carried writes list"
POOL_NAME = "other body lines"
POOL_SOURCE_PREFIX = POOL_NAME + ": "
_FUNCTION_LINE = re.compile(r"(?:async )?function\b|(?:const|let) \w+ = (?:async )?\(?[\w, ]*\)? =>")
_CONTROL_LINE = re.compile(r"(?:if|else|for|while|try|switch|\{|\})")
_DECL_LINE = re.compile(r"(?:let|const|var) ")


def pool_source(line: str) -> str:
    """The source class of one pooled body line: staged-prompt reads, functions, control flow, declarations, or other."""
    head = line.lstrip()
    if "_readStagedPrompt(" in line:
        return "staged-prompt reads"
    if _FUNCTION_LINE.match(head):
        return "functions"
    if _CONTROL_LINE.match(head):
        return "control flow"
    if _DECL_LINE.match(head):
        return "declarations"
    return "other"


def pool_source_parts(lines: Sequence[str]) -> dict[str, str]:
    """`lines` grouped by `pool_source`, as `"other body lines: <source>"` -> joined text."""
    groups: dict[str, list[str]] = {}
    for line in lines:
        groups.setdefault(POOL_SOURCE_PREFIX + pool_source(line), []).append(line)
    return {name: "\n".join(group) for name, group in groups.items()}


def cap_refusal(total: int, cap: int, components: Sequence[tuple[str, int]]) -> str:
    """The refusal text for a script of `total` bytes over `cap`, naming the largest of `components` (ranked or not). Component sizes may be pre-hoist, so they need not sum to `total`.

    `components` named `"other body lines: <source>"` are the pool's breakdown, not rivals of it: they are never the
    largest, and when the pool is the largest the text lists them by size."""
    head = f"composed ask script is over the Workflow runner's {cap}-byte cap: {total} bytes"
    whole = [c for c in components if not c[0].startswith(POOL_SOURCE_PREFIX)]
    if not whole:
        return head
    name, n = max(whole, key=lambda c: c[1])
    out = f"{head}; largest inlined component {name} ({n} bytes)"
    if name == WRITES_COMPONENT_NAME:
        out += "; split: narrow writes to the merge overlap"
    else:
        out += f"; split: {-(-total // cap)} parts, moving {name} out first"
    sources = sorted((c for c in components if c[0].startswith(POOL_SOURCE_PREFIX)), key=lambda c: -c[1])
    if name == POOL_NAME and sources:
        out += "; by source: " + ", ".join(f"{s[len(POOL_SOURCE_PREFIX):]} ({b} bytes)" for s, b in sources)
    return out
