"""Deterministic routing of research legs in a UE-declared repo to the ue-addon entry point.

`route_for` names the agent every research leg takes, `ROUTING_CLAUSE` is the one prompt line that
carries it, `band_search_refusal` judges the `ue_bands_searched` proof block of a research-found doc, and
`brief_sends_ue_to_web` flags a composed brief that points UE research at the web. Pure path and JSON
reads, no subprocess.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional, Union

from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ue_project_detection import is_ue_repo

UE_SOURCE = "unreal"
BAND_PROOF_KEY = "ue_bands_searched"
UE_ADDON_PLUGIN = "example-retrieval-repo-ue-addon"


def route_for(repo_root: Any, *, roots: Optional[Iterable[Any]] = None, defs: Any = None) -> Union[None, dict, str]:
    """`None` when `repo_root` is not a UE repo; else `{agent_type, source}` for the ue-addon research agent.

    The agent is the non-missing pre-planning provider whose plugin is `UE_ADDON_PLUGIN`, never the first
    provider (another plugin's ue-territory declaration sorts ahead of it). When that provider is absent or
    its agent is not installed the result is a refusal string naming the plugin; callers must not fall back to the web.
    """
    if repo_root is None or not is_ue_repo(repo_root):
        return None
    found = _belts.resolve(_belts.SLOT_PRE_PLANNING, repo_root, writes=(), roots=roots, defs=defs)["providers"]
    addon = [p for p in found if p.get("plugin") == UE_ADDON_PLUGIN]
    if not addon:
        return f"UE repo research cannot route: plugin {UE_ADDON_PLUGIN} declares no pre-planning provider; install it, never fall back to the web"
    if addon[0].get("missing"):
        return f"UE repo research cannot route: the agent {addon[0].get('agent_type')} of plugin {UE_ADDON_PLUGIN} is not installed; install it, never fall back to the web"
    return {"agent_type": addon[0]["agent_type"], "source": UE_SOURCE}


def ROUTING_CLAUSE(route: Mapping[str, Any]) -> str:  # noqa: N802 - named constant-style by contract
    """The one register line that sends a research leg to `route["agent_type"]` over the UE corpus."""
    return (
        f"Unreal Engine repo: research goes to {route['agent_type']} via project_semantic_search "
        f"source={route.get('source', UE_SOURCE)} and the UE corpus tools; no WebSearch or WebFetch for an Unreal fact."
    )


def band_search_refusal(found_doc: Any) -> Optional[str]:
    """`None` when `found_doc[BAND_PROOF_KEY]` proves a UE band search (source unreal, non-empty string `bands`, integer `queries` >= 1); else the reason."""
    proof = found_doc.get(BAND_PROOF_KEY) if isinstance(found_doc, Mapping) else None
    if not isinstance(proof, Mapping):
        return f"research-found-material has no {BAND_PROOF_KEY} block proving the UE bands were searched"
    if proof.get("source") != UE_SOURCE:
        return f"{BAND_PROOF_KEY}.source must be {UE_SOURCE!r}, got {proof.get('source')!r}"
    bands = proof.get("bands")
    if not isinstance(bands, list) or not bands or not all(isinstance(b, str) and b.strip() for b in bands):
        return f"{BAND_PROOF_KEY}.bands must be a non-empty list of band id strings"
    queries = proof.get("queries")
    if isinstance(queries, bool) or not isinstance(queries, int) or queries < 1:
        return f"{BAND_PROOF_KEY}.queries must be an integer >= 1"
    return None


_UE_TOPIC = re.compile(
    r"\bunreal\b|\bUE[45]?\b|\bUE_\w+|\bUObject\b|\bAActor\b|\bUActorComponent\b|\bBlueprints?\b|\bNiagara\b|\bLumen\b"
    r"|\bNanite\b|\bGameplay Ability\b|\bGAS\b|\.uproject\b|\.uplugin\b|\bUnrealBuildTool\b|\bMetaHuman\b",
    re.IGNORECASE,
)
_WEB_TOOL = re.compile(r"\bWebSearch\b|\bWebFetch\b|\bweb[- ]?search\b|\bsearch the web\b|\bbrowse the web\b|\bthe open web\b|https?://", re.IGNORECASE)
_NEGATED_WEB = re.compile(
    r"\b(?:no|never|not|without|don't|do not|must not|avoid)\b[^.\n]{0,60}(?:WebSearch|WebFetch|web[- ]?search|the web|open web)",
    re.IGNORECASE,
)


def brief_sends_ue_to_web(text: Any) -> bool:
    """Whether `text` names a UE topic and also directs research at the web (a web tool, a web-search phrase or a URL) in a non-negated sentence."""
    if not isinstance(text, str) or not _UE_TOPIC.search(text):
        return False
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if _WEB_TOOL.search(sentence) and not _NEGATED_WEB.search(sentence):
            return True
    return False
