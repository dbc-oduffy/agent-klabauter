"""Resolver for the plugin-declared research-belt slots: `<plugin>/pre-planning-stage.json` and
`<plugin>/end-of-run-research-check.json` under every installed plugin root, validated in process and
returned as one provider per matching declaration. Never raises; an invalid declaration is named in `issues`.
"""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional, Sequence

from coordinator_core.ops.dispatch_emit import ue_route_source
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _plugin_name, installed_plugin_roots
from coordinator_core.ue_project_detection import declared_ue

SLOT_PRE_PLANNING = "pre-planning"
SLOT_END_OF_RUN = "end-of-run"

DECLARATION_FILE = {
    SLOT_PRE_PLANNING: "pre-planning-stage.json",
    SLOT_END_OF_RUN: "end-of-run-research-check.json",
}
_SCHEMA_NAME = {
    SLOT_PRE_PLANNING: "plugin-pre-planning-stage",
    SLOT_END_OF_RUN: "plugin-end-of-run-research-check",
}
_DEFAULT_MODEL = {SLOT_PRE_PLANNING: "opus", SLOT_END_OF_RUN: "sonnet"}

CONTRACT_JSON_ONLY = "json-only"
CONTRACT_JSON_AND_BASIS = "json-and-basis"
OUTPUT_CONTRACTS = (CONTRACT_JSON_ONLY, CONTRACT_JSON_AND_BASIS)


def owes_basis(provider: Any) -> bool:
    """Whether a pre-planning `provider` owes `corpus-basis.md`: every declaration but an explicit json-only one does."""
    return not (isinstance(provider, dict) and provider.get("output_contract") == CONTRACT_JSON_ONLY)


SIZING_ORDER = ("XS", "S", "M", "L", "XL", "XXL")
_MIN_SIZING = {SLOT_PRE_PLANNING: SIZING_ORDER, SLOT_END_OF_RUN: SIZING_ORDER[:4]}
_TRIGGER_KINDS = ("ue-territory", "path-segment", "path-suffix", "repo-holds", "ancestor-holds")
_PROJECT_SUFFIXES = (".uplugin", ".uproject")
_UE_SUFFIXES = _PROJECT_SUFFIXES + (".cpp", ".h", ".hpp", ".inl", ".cs", ".uasset", ".umap")
_SELECTS = re.compile(r"^[a-z0-9-]+:[a-z0-9-]+$")
_ALLOWED_KEYS = {
    SLOT_PRE_PLANNING: {"schema", "schema_version", "selects", "model", "min_sizing", "research_items_any_size", "output_contract", "write_triggers"},
    SLOT_END_OF_RUN: {"schema", "schema_version", "selects", "model", "min_sizing", "aligns_against", "write_triggers"},
}
_REQUIRED_KEYS = {
    SLOT_PRE_PLANNING: ("schema", "schema_version", "selects", "write_triggers", "min_sizing"),
    SLOT_END_OF_RUN: ("schema", "schema_version", "selects", "write_triggers", "min_sizing", "aligns_against"),
}


def _holds(directory: Path, pattern: str) -> bool:
    try:
        return directory.is_dir() and any(directory.glob(pattern))
    except (OSError, ValueError, NotImplementedError):
        return False


def _parts(raw: Any) -> list[str]:
    return [p for p in PurePosixPath(str(raw).replace("\\", "/")).parts if p not in ("/", ".")]


def writes_touch_ue_surface(writes: Sequence[str], root: Path, *, source_files: bool = True) -> bool:
    """Whether any repo-relative write is a UE surface: under a `Plugins` segment, a file with a `_UE_SUFFIXES` extension (`.uplugin`, `.uproject`, C++/C# source, `.uasset`, `.umap`), or beneath a `.uplugin` holder.

    `source_files=False` narrows the extensions to `.uplugin`/`.uproject`.
    """
    suffixes = _UE_SUFFIXES if source_files else _PROJECT_SUFFIXES
    for raw in writes:
        parts = _parts(raw)
        if not parts:
            continue
        if any(p.lower() == "plugins" for p in parts) or parts[-1].lower().endswith(suffixes):
            return True
        top = len(parts) if str(raw).replace("\\", "/").endswith("/") else len(parts) - 1
        if any(_holds(root.joinpath(*parts[:d]), "*.uplugin") for d in range(top, 0, -1)):
            return True
    return False


def _ue_territory(writes: Sequence[str], root: Path, *, repo_wide: bool = True) -> bool:
    ue_repo = _holds(root, "*.uproject") or ue_route_source.is_ue_repo(root)
    if repo_wide and ue_repo:
        return True
    return writes_touch_ue_surface(writes, root, source_files=ue_repo and not repo_wide)


def trigger_fires(trigger: dict, writes: Sequence[str], repo_root: Any, *, repo_wide: bool = True) -> bool:
    """Whether one write trigger matches the repo-relative `writes` under `repo_root` (the five DoE kinds).

    `repo_wide=False` makes `ue-territory` fire on the writes' UE surface alone, not on the repo being a UE repo.
    """
    kind, value = trigger.get("kind"), trigger.get("value")
    root = Path(repo_root)
    if kind == "ue-territory":
        return _ue_territory(writes, root, repo_wide=repo_wide)
    if kind == "repo-holds":
        return isinstance(value, str) and _holds(root, value)
    if not isinstance(value, str):
        return False
    for raw in writes:
        parts = _parts(raw)
        if not parts:
            continue
        if kind == "path-segment" and any(p.lower() == value.lower() for p in parts):
            return True
        if kind == "path-suffix" and parts[-1].lower().endswith(value.lower()):
            return True
        if kind == "ancestor-holds":
            top = len(parts) if str(raw).replace("\\", "/").endswith("/") else len(parts) - 1
            if any(_holds(root.joinpath(*parts[:d]), value) for d in range(top, 0, -1)):
                return True
    return False


def _trigger_errors(triggers: Any) -> list[str]:
    if not isinstance(triggers, list) or not triggers:
        return ["write_triggers must be a non-empty list"]
    errs: list[str] = []
    for t in triggers:
        if not isinstance(t, dict) or t.get("kind") not in _TRIGGER_KINDS or set(t) - {"kind", "value"}:
            errs.append(f"write trigger {t!r} must be an object with a kind in {list(_TRIGGER_KINDS)} and only kind/value keys")
        elif t["kind"] == "ue-territory":
            if "value" in t:
                errs.append("ue-territory trigger takes no value")
        elif not (isinstance(t.get("value"), str) and t["value"]):
            errs.append(f"write trigger kind {t['kind']!r} needs a non-empty string value")
    return errs


def validate_declaration(slot: str, plugin: str, doc: Any) -> list[str]:
    """Violations of the DoE schema for `slot` plus the declaring-plugin namespace rule; empty when valid."""
    if not isinstance(doc, dict):
        return ["declaration is not an object"]
    errs = [f"missing required key {k!r}" for k in _REQUIRED_KEYS[slot] if k not in doc]
    errs += [f"unknown key {k!r}" for k in sorted(set(doc) - _ALLOWED_KEYS[slot])]
    if "schema" in doc and doc["schema"] != _SCHEMA_NAME[slot]:
        errs.append(f"schema must be {_SCHEMA_NAME[slot]!r}")
    version = doc.get("schema_version")
    if "schema_version" in doc and (isinstance(version, bool) or version != 1):
        errs.append("schema_version must be 1")
    selects = doc.get("selects")
    if "selects" in doc:
        if not (isinstance(selects, str) and _SELECTS.match(selects)):
            errs.append(f"selects {selects!r} must match <plugin>:<agent>")
        elif not selects.startswith(f"{plugin}:"):
            errs.append(f"selects {selects!r} must be an agent in the declaring plugin's own namespace '{plugin}:'")
    if "model" in doc and not (isinstance(doc["model"], str) and doc["model"]):
        errs.append("model, when present, must be a non-empty string")
    if "min_sizing" in doc and doc["min_sizing"] not in _MIN_SIZING[slot]:
        errs.append(f"min_sizing {doc['min_sizing']!r} must be one of {list(_MIN_SIZING[slot])}")
    if "research_items_any_size" in doc and not isinstance(doc["research_items_any_size"], bool):
        errs.append("research_items_any_size must be a boolean")
    if "output_contract" in doc and doc["output_contract"] not in OUTPUT_CONTRACTS:
        errs.append(f"output_contract must be one of {list(OUTPUT_CONTRACTS)}")
    if "aligns_against" in doc and doc["aligns_against"] != "research-found-material":
        errs.append("aligns_against must be 'research-found-material'")
    if "write_triggers" in doc:
        errs += _trigger_errors(doc["write_triggers"])
    return errs


def _file_pin(path: Path) -> Optional[str]:
    from coordinator_core.hooks.block_unenumerated_agent_type import _frontmatter_of, declared_model_pin

    try:
        fm = _frontmatter_of(path)
        return declared_model_pin(fm) if fm else None
    except (OSError, ValueError):
        return None


def _model(slot: str, agent_type: str, defs: Any, declared: Optional[str], agent_file: Path) -> str:
    """`emit._AGENT_MODELS`, then the installed pin, then the declaration's, then the slot default."""
    from coordinator_core.ops.dispatch_emit.agent_route import RouteAdmissionError, _model_of

    try:
        return _model_of(agent_type, defs)
    except RouteAdmissionError:
        pass
    return _file_pin(agent_file) or declared or _DEFAULT_MODEL[slot]


def resolve(
    slot: str,
    repo_root: Any,
    *,
    writes: Iterable[str],
    roots: Optional[Iterable[Path]] = None,
    defs: Any = None,
) -> dict:
    """`{providers, issues}` for `slot` (`SLOT_PRE_PLANNING` or `SLOT_END_OF_RUN`) under `repo_root`.

    Every installed declaration whose write triggers match `writes` is a provider, ordered by plugin
    name; two plugins selecting agents never collapse, and roots naming one plugin are one provider.
    A provider is `{plugin, agent_type, model, min_sizing, research_items_any_size, any_size, missing}`:
    `any_size` is true when the repo declares itself UE and a ue-territory trigger matched, and
    `missing` when the selected agent is not installed (kept, never dropped). A pre-planning provider also
    carries `output_contract` (`json-only` or `json-and-basis`) when its declaration names one; absent, it owes
    `corpus-basis.md` as before (`owes_basis`). An invalid declaration is
    skipped into `issues`; nothing here raises. Gate on size with `size_allows`. Either slot, given
    non-empty `writes`, selects a `ue-territory` declaration by the writes' UE surface
    (`writes_touch_ue_surface`), not by the repo alone; with no `writes` the repo decides.
    """
    if slot not in DECLARATION_FILE:
        return {"providers": [], "issues": [f"unknown research-belt slot {slot!r}"]}
    issues: list[str] = []
    try:
        if defs is None:
            from coordinator_core.ops.dispatch_emit.agent_route import _Definitions

            defs = _Definitions()
        root_list = list(installed_plugin_roots() if roots is None else roots)
        write_list = [str(w) for w in (writes or [])]
    except Exception as exc:
        return {"providers": [], "issues": [f"research-belt resolve could not start: {type(exc).__name__}: {exc}"]}
    found: dict[str, dict] = {}
    for root in root_list:
        root = Path(root)
        plugin = _plugin_name(root)
        decl = root / DECLARATION_FILE[slot]
        try:
            if not decl.is_file():
                continue
            doc = json.loads(decl.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(f"{plugin}: {decl.name} unreadable: {exc}")
            continue
        errs = validate_declaration(slot, plugin, doc)
        if errs:
            issues.append(f"{plugin}: {decl.name} skipped: " + "; ".join(errs))
            continue
        if plugin in found:
            continue
        try:
            triggers = doc["write_triggers"]
            by_diff = bool(write_list)
            fired = [t for t in triggers if trigger_fires(t, write_list, repo_root, repo_wide=not by_diff)]
            if not fired:
                continue
            agent_type = doc["selects"]
            agent_file = root / "agents" / f"{agent_type.partition(':')[2]}.md"
            missing = defs.get(agent_type) is None and not agent_file.is_file()
            found[plugin] = {
                "plugin": plugin,
                "agent_type": agent_type,
                "model": _model(slot, agent_type, defs, doc.get("model"), agent_file),
                "min_sizing": doc["min_sizing"],
                "research_items_any_size": bool(doc.get("research_items_any_size", False)),
                "any_size": declared_ue(repo_root) is True and any(t["kind"] == "ue-territory" for t in fired),
                "missing": missing,
            }
            if slot == SLOT_PRE_PLANNING and "output_contract" in doc:
                found[plugin]["output_contract"] = doc["output_contract"]
        except Exception as exc:
            issues.append(f"{plugin}: {decl.name} skipped: {type(exc).__name__}: {exc}")
    return {"providers": [found[p] for p in sorted(found)], "issues": list(dict.fromkeys(issues))}


def size_allows(provider: dict, tshirt: Optional[str], *, research_item: bool = False, owed: bool = False) -> bool:
    """Whether `provider` runs at `tshirt`: any_size, a research item with research_items_any_size, or
    `tshirt` at or above the provider's min_sizing in XS..XXL order. An unrecognised or absent `tshirt` runs it;
    `pipeline_compose.resolve_research_belts` instead treats an absent `tshirt` as unknown and runs only any-size providers.
    `owed` is true when the provider's slot is in `ue_mandatory_belt.mandatory_slots` for the run: the engine
    requires that slot, so its declared providers run whatever their min_sizing."""
    if owed or provider.get("any_size") or (research_item and provider.get("research_items_any_size")):
        return True
    size = str(tshirt or "").strip().upper()
    floor = provider.get("min_sizing")
    if size not in SIZING_ORDER or floor not in SIZING_ORDER:
        return True
    return SIZING_ORDER.index(size) >= SIZING_ORDER.index(floor)
