"""Deterministic routing of research legs in a UE-declared repo to the ue-addon entry point.

`route_for` names the agent every research leg takes, `ROUTING_CLAUSE` is the one prompt line that
carries it, `band_search_refusal` judges the `ue_bands_searched` proof block of a research-found doc, and
`brief_sends_ue_to_web` flags a composed brief that points UE research at the web. Pure path and JSON
reads, no subprocess.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _plugin_name
from coordinator_core.ue_project_detection import is_ue_repo

UE_SOURCE = "unreal"
BAND_PROOF_KEY = "ue_bands_searched"
_RESEARCHER_ROLE = re.compile(r"^ue-research(?:-|$)")


def researcher_providers(providers: Iterable[Any]) -> list[dict]:
    """The pre-planning `providers` (as `research_belts.resolve` returns them for a UE repo) whose agent holds the UE researcher role: its agent name, after `<plugin>:`, starts `ue-research`."""
    return [
        p for p in providers
        if isinstance(p, Mapping) and isinstance(p.get("agent_type"), str) and _RESEARCHER_ROLE.search(p["agent_type"].partition(":")[2])
    ]


def addon_plugins(providers: Iterable[Any]) -> set[str]:
    """Plugin names of every `researcher_providers(providers)` entry, missing agents included."""
    return {p["plugin"] for p in researcher_providers(providers) if isinstance(p.get("plugin"), str)}


def _provenance(plugin: str, roots: list[Path]) -> dict:
    """`{root, declaration}` (posix strings) of the installed root named `plugin` that carries its pre-planning declaration; empty strings when no listed root does."""
    for root in roots:
        if _plugin_name(root) == plugin and (root / _belts.DECLARATION_FILE[_belts.SLOT_PRE_PLANNING]).is_file():
            return {"root": root.as_posix(), "declaration": (root / _belts.DECLARATION_FILE[_belts.SLOT_PRE_PLANNING]).as_posix()}
    return {"root": "", "declaration": ""}


def _installed_roots(roots: Optional[Iterable[Any]]) -> list[Path]:
    """The installed plugin roots as paths; raises when listing them fails."""
    return [Path(r) for r in (_belts.installed_plugin_roots() if roots is None else roots)]


def route_for(repo_root: Any, *, roots: Optional[Iterable[Any]] = None, defs: Any = None) -> Union[None, dict, str]:
    """`None` when `repo_root` is not a UE repo; else `{agent_type, source, plugin, root, declaration}` for the UE researcher agent.

    `plugin`, `root` and `declaration` are the provenance of the binding: the provider's plugin name and the
    installed root and declaration file it was read from. The agent comes from `research_belts.resolve` over the installed plugin roots: the one provider holding
    the researcher role (`researcher_providers`), never the first provider (another plugin's ue-territory declaration
    sorts ahead of it) and never a plugin name written here. No such provider, two distinct plugins holding the role, or
    an agent not installed each give a refusal string; callers must not fall back to the web.
    """
    return _route(repo_root, roots, defs)[0]


def _route(repo_root: Any, roots: Optional[Iterable[Any]], defs: Any) -> tuple[Union[None, dict, str], Optional[list[Path]]]:
    """`(route_for result, installed roots)`; the roots are None when the repo is not UE or listing them failed."""
    if repo_root is None or not is_ue_repo(repo_root):
        return None, None
    try:
        root_list = _installed_roots(roots)
    except Exception as exc:
        return f"UE repo research cannot route: the installed plugin roots could not be listed ({type(exc).__name__}: {exc}); never fall back to the web", None
    found = _belts.resolve(_belts.SLOT_PRE_PLANNING, repo_root, writes=(), roots=root_list, defs=defs)["providers"]
    addon = researcher_providers(found)
    if not addon:
        return ("UE repo research cannot route: no installed plugin declares a UE researcher pre-planning provider; install the UE addon, never fall back to the web", root_list)
    plugins = sorted(addon_plugins(addon))
    if len(plugins) > 1:
        return (f"UE repo research cannot route: plugins {', '.join(plugins)} each declare a UE researcher pre-planning provider; keep one installed, never fall back to the web", root_list)
    if addon[0].get("missing"):
        return (f"UE repo research cannot route: the agent {addon[0].get('agent_type')} of plugin {plugins[0]} is not installed; install it, never fall back to the web", root_list)
    return ({"agent_type": addon[0]["agent_type"], "source": UE_SOURCE, "plugin": plugins[0], **_provenance(plugins[0], root_list)}, root_list)


def engine_identity() -> dict:
    """`{engine_root, checkout}` of the engine that resolved the providers: the root holding this package and its git HEAD sha read from `.git` (empty string when unreadable).

    The installed-provider witness; the published-tree verifier is a separate check and never substitutes.
    """
    root = Path(__file__).resolve().parents[3]
    head = ""
    try:
        git = root / ".git"
        if git.is_file():
            git = root / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
        ref = (git / "HEAD").read_text(encoding="utf-8").strip()
        if ref.startswith("ref:"):
            ref_path = git / ref.partition(":")[2].strip()
            head = ref_path.read_text(encoding="utf-8").strip() if ref_path.is_file() else ""
            if not head and (git / "packed-refs").is_file():
                name = ref.partition(":")[2].strip()
                for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + name):
                        head = line.split()[0]
        else:
            head = ref
    except OSError:
        head = ""
    return {"engine_root": root.as_posix(), "checkout": head}


def registration_check(repo_root: Any, *, roots: Optional[Iterable[Any]] = None, defs: Any = None) -> dict:
    """Read-only report of which UE researcher pre-planning provider the installed engine resolves for `repo_root`.

    `{ue_repo, route, refusal, providers, engine}`: `engine` is `engine_identity()`, `route` is the `route_for` binding (or None), `refusal` its refusal
    text (or None), and `providers` one `{plugin, agent_type, missing, researcher, root, declaration}` per
    resolved pre-planning provider. Reads declarations only; writes nothing, spawns nothing.
    """
    route, root_list = _route(repo_root, roots, defs)
    if route is None:
        return {"ue_repo": False, "route": None, "refusal": None, "providers": [], "engine": engine_identity()}
    if root_list is None:
        return {"ue_repo": True, "route": None, "refusal": route, "providers": [], "engine": engine_identity()}
    found = _belts.resolve(_belts.SLOT_PRE_PLANNING, repo_root, writes=(), roots=root_list, defs=defs)["providers"]
    held = {id(p) for p in researcher_providers(found)}
    providers = [
        {"plugin": p.get("plugin"), "agent_type": p.get("agent_type"), "missing": bool(p.get("missing")),
         "researcher": id(p) in held, **_provenance(str(p.get("plugin")), root_list)}
        for p in found
    ]
    return {
        "ue_repo": True,
        "route": None if isinstance(route, str) else route,
        "refusal": route if isinstance(route, str) else None,
        "providers": providers,
        "engine": engine_identity(),
    }


def ROUTING_CLAUSE(route: Mapping[str, Any]) -> str:  # noqa: N802 - named constant-style by contract
    """The one register line that sends a research leg to `route["agent_type"]` over the UE corpus."""
    return (
        f"Unreal Engine repo: research goes to {route['agent_type']} via project_semantic_search "
        f"source={route.get('source', UE_SOURCE)} and the UE corpus tools; no WebSearch or WebFetch for an Unreal fact."
    )


def compose_route(repo_root: Any) -> Optional[dict]:
    """`None` outside a UE repo; else `{clause, agent_type, model, source, plugin}` for the resolved researcher, or `{clause}` alone (the refusal text) when it cannot route."""
    route, root_list = _route(repo_root, None, None)
    if route is None:
        return None
    if isinstance(route, str):
        return {"clause": route}
    providers = _belts.resolve(_belts.SLOT_PRE_PLANNING, repo_root, writes=(), roots=root_list)["providers"]
    model = next((p.get("model") for p in providers if p.get("agent_type") == route["agent_type"]), None)
    return {**route, "model": model, "clause": ROUTING_CLAUSE(route)}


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
_UE_TOPIC_STANDALONE = re.compile(
    r"(?<![\w-])(?:unreal-engine|" + _UE_TOPIC.pattern + r")(?![\w-])", re.IGNORECASE
)


def topic_is_ue(text: Any) -> bool:
    """Whether `text` names an Unreal topic as a standalone term; a hyphenated identifier (`ue-addon`, `example-game-workbench-repo`) is not a topic mention."""
    return isinstance(text, str) and _UE_TOPIC_STANDALONE.search(text) is not None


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


def main(argv: Optional[list[str]] = None) -> int:
    """Print `registration_check` for the repo named by `argv[0]` as JSON; exit 0 when it binds or the repo is not UE, 1 on refusal."""
    args = sys.argv[1:] if argv is None else argv
    report = registration_check(Path(args[0]) if args else Path.cwd())
    print(json.dumps(report, sort_keys=True))
    return 1 if report["refusal"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
