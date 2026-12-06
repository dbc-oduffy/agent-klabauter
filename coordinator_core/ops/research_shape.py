"""coordinator_core.ops.research_shape — research block -> tier, reason, ordered pipelines.

Purpose: `shape()` maps a sizing's research block (value_class, appetite, sources, depth) to the
tier the run executes at, a reason naming the notch and any floor, and the ordered manifest names.
Pure; the `research.shape` handler only unwraps params.

Negative-spec: reads no sizing from disk (the caller passes its block); authors no manifest and
composes no script.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops import _research_contract as rc

_DEFAULT_APPETITE = "medium"
_DEFAULT_SOURCES = ("web",)


def _choice(research: Mapping, key: str, allowed: tuple[str, ...], default: Optional[str]) -> str:
    value = research.get(key, default)
    if value not in allowed:
        raise ValueError(f"research.{key}={value!r} is not one of {list(allowed)}")
    return value


def shape(research: Mapping) -> dict[str, Any]:
    """Return {tier, reason, pipelines, flags}; `flags` is per pipeline, bound by research_emit.segments_for.

    Effective sources are the declared `sources` (default web, only when there are no seeds), then
    the sources `research.seeds` feed (rc.seed_sources). Any seed floors scouts to corpus.

    `depth` (ladder standard < deep < deeper < deepest) reaches the repo manifest only: `deep` and
    `deeper` run Sonnet scouts, `deepest` adds the relay pass. Haiku scouts are the `standard`
    default and the documented failure on large repos. Depth is independent of value_class:
    only class `unblock` runs the unblock team.

    Class `spike` is tier spike with the one pipeline `spike` at every appetite; sources, seeds and
    depth add no segments to it.

    Raises ValueError on an unknown value_class, appetite, source, seed kind or depth.
    """
    value_class = _choice(research, "value_class", rc.VALUE_CLASSES, None)
    appetite = _choice(research, "appetite", rc.APPETITES, _DEFAULT_APPETITE)
    if value_class == rc.SPIKE_CLASS:
        tier = rc.TIER_TABLE[value_class][appetite]
        job = rc.PIPELINE_JOBS[rc.SPIKE_PIPELINE]
        return {
            "tier": tier,
            "reason": f"{value_class} at {appetite} appetite -> {tier}; runs {rc.SPIKE_PIPELINE}: {job}",
            "pipelines": [rc.SPIKE_PIPELINE],
            "flags": {},
        }
    seeds = research.get("seeds") or []
    seeded = rc.seed_sources(seeds)
    raw_sources = research.get("sources") or ([] if seeds else list(_DEFAULT_SOURCES))
    sources: list[str] = []
    for s in raw_sources:
        if s not in rc.SOURCES:
            raise ValueError(f"research.sources entry {s!r} is not one of {list(rc.SOURCES)}")
        if s not in sources:
            sources.append(s)
    sources += [s for s in seeded if s not in sources]
    depth = _choice(research, "depth", rc.DEPTHS, "standard")
    primary = research.get(rc.PRIMARY_KEY)
    if primary is not None:
        if primary not in rc.PRIMARIES:
            raise ValueError(f"research.primary={primary!r} is not one of {list(rc.PRIMARIES)}")
        if primary not in sources:
            raise ValueError(f"research.primary={primary!r} needs {primary!r} in the effective sources")

    tier = rc.TIER_TABLE[value_class][appetite]
    reason = f"{value_class} at {appetite} appetite -> {tier}"
    floor = [s for s in sources if s in rc.FLOOR_SOURCES]
    if tier == "scouts" and floor:
        tier = "corpus"
        reason += f"; floor raised scouts to corpus (sources: {', '.join(floor)})"
    elif tier == "scouts" and seeds:
        tier = "corpus"
        reason += "; floor raised scouts to corpus (seeds)"

    if tier == "scouts":
        pipelines = [rc.SCOUTS_PIPELINE]
    elif tier == "unblock":
        # A named source with no unblock specialist runs its own corpus ahead of the team, or unblock
        # would drop it while the preflight still runs (named sources are honoured above scouts).
        pipelines = [
            s
            for s in sources
            if s not in rc.SOURCE_SPECIALIST or s in seeded or s == primary
        ] + [rc.DEEP_PIPELINE]
    else:
        pipelines = list(sources)
    if primary is not None:
        pipelines = [primary] + [p for p in pipelines if p != primary]
        if "notebooklm" in sources:
            pipelines.insert(pipelines.index("notebooklm"), rc.PREFLIGHT_PIPELINE)
    elif "notebooklm" in sources:
        pipelines.insert(0, rc.PREFLIGHT_PIPELINE)
    flags: dict[str, dict[str, str]] = {}
    if "repo" in pipelines and depth != "standard":
        flags["repo"] = {"sonnet_scouts": "true", **({"deepest": "true"} if depth == "deepest" else {})}
    jobs = [f"{p}: {rc.PIPELINE_JOBS[p]}" for p in pipelines if p in rc.PIPELINE_JOBS]
    if jobs:
        reason += "; runs " + "; ".join(jobs)
    result: dict[str, Any] = {"tier": tier, "reason": reason, "pipelines": pipelines, "flags": flags}
    if primary is not None:
        result[rc.PRIMARY_KEY] = primary
    return result


@register_op("research.shape")
def _research_shape(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC ``research.shape`` handler. Params: ``research`` (mapping, required)."""
    research = params.get("research")
    if not isinstance(research, Mapping):
        raise ValueError("research.shape requires a `research` mapping")
    return shape(research)
