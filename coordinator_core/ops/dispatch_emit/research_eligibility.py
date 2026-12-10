"""Whether a research block can emit in a repo: the one predicate the router and the emitter share.

`eligible_pipelines` is the web-drop rule `research_emit.segments_for` applies; `research_eligibility`
runs it over `research_shape.shape` for the repo at `root`. Imports only `research_shape` and
`ue_research_route`; `research_emit` imports this module, never the reverse.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional, TypedDict

from coordinator_core.ops import research_shape
from coordinator_core.ops.dispatch_emit import ue_research_route as _ue_route

WEB_PIPELINE = "web"
FALLBACK_ROUTE = "plan"
NO_PIPELINE_REASON = "UE repo research composes no web pipeline, and the shape names no other"


class Eligibility(TypedDict):
    """`eligible` is False when no pipeline remains; `dropped` are the shape pipelines removed; `reason` is "" when eligible; `fallback_route` is None when eligible."""

    eligible: bool
    pipelines: list[str]
    dropped: list[str]
    reason: str
    fallback_route: Optional[str]


def eligible_pipelines(shape: Mapping[str, Any], ue_route: Any) -> list[str]:
    """`shape["pipelines"]` in order, minus the web pipeline when `ue_route` is truthy (a UE repo's route)."""
    return [p for p in shape["pipelines"] if not (ue_route and p == WEB_PIPELINE)]


def _ue_route_of(root: Path) -> Optional[dict]:
    route = _ue_route.route_for(root)
    return None if isinstance(route, str) else route


def web_restricted(topic: str) -> bool:
    """Whether the UE no-web rule applies to research on `topic`: an Unreal topic, or no topic text at all (restricted, as before)."""
    return not topic.strip() or _ue_route.topic_is_ue(topic)


def research_eligibility(root: Path, research: Mapping[str, Any], topic: str = "") -> Eligibility:
    """Eligibility of the `research` block at repo `root` for research on `topic` (the ask, intent and question text); raises ValueError as `research_shape.shape` does on an invalid block."""
    shape = research_shape.shape(research)
    pipelines = eligible_pipelines(shape, _ue_route_of(root) if web_restricted(topic) else None)
    dropped = [p for p in shape["pipelines"] if p not in pipelines]
    if pipelines:
        return {"eligible": True, "pipelines": pipelines, "dropped": dropped, "reason": "", "fallback_route": None}
    return {
        "eligible": False,
        "pipelines": [],
        "dropped": dropped,
        "reason": NO_PIPELINE_REASON,
        "fallback_route": FALLBACK_ROUTE,
    }
