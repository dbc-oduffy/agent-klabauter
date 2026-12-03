"""Mandatory research belts in a UE-declared repo, and the run block that holds every UE repo until they are in place.

`mandatory_slots` answers whether a run of a given size must carry both belts; `run_block_refusal`
answers whether `dispatch.emit` is still refused for the repo. Pure path and JSON reads, no subprocess.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit.ask_contract import BELT_CAUSE_DECLARATION_MISSING
from coordinator_core.ops.dispatch_emit.plugin_review_overlay import _plugin_name, installed_plugin_roots
from coordinator_core.ue_project_detection import is_ue_repo

CAUSE_DECLARATION_MISSING = BELT_CAUSE_DECLARATION_MISSING
HOOK_EVENT = "SubagentStop"
HOOKS_FILE = Path("hooks") / "hooks.json"
_MANDATORY_FLOOR = "M"
MANDATORY_FLOOR = _MANDATORY_FLOOR
_BOTH = (_belts.SLOT_PRE_PLANNING, _belts.SLOT_END_OF_RUN)


def mandatory_slots(repo_root: Any, tshirt: Optional[str], writes: Optional[Sequence[str]] = None) -> tuple[str, ...]:
    """Both belt slots when `repo_root` is a UE repo and `tshirt` is absent, unrecognised or at least M; else `()`.

    Rank is the index in `research_belts.SIZING_ORDER`, the order `size_allows` gates providers by.
    Given non-empty repo-relative `writes` with no UE surface (`research_belts.writes_touch_ue_surface`),
    only the pre-planning slot is owed; absent or empty `writes` leave both owed.
    """
    if not is_ue_repo(repo_root):
        return ()
    size = str(tshirt or "").strip().upper()
    order = _belts.SIZING_ORDER
    if size in order and order.index(size) < order.index(_MANDATORY_FLOOR):
        return ()
    known = [str(w) for w in (writes or []) if str(w).strip()]
    if known and not _belts.writes_touch_ue_surface(known, Path(str(repo_root))):
        return (_belts.SLOT_PRE_PLANNING,)
    return _BOTH


def missing_mandatory(mandatory: Iterable[str], providers_by_slot: Mapping[str, Sequence[Any]]) -> list[tuple[str, str]]:
    """`(slot, "declaration_missing")` for each mandatory slot that has no provider."""
    return [(slot, CAUSE_DECLARATION_MISSING) for slot in mandatory if not providers_by_slot.get(slot)]


_GUARD_PATH = "hooks/scripts/ue_research_first_stop_guard.py"
_GUARD_ARG = "${CLAUDE_PLUGIN_ROOT}/" + _GUARD_PATH
_PYTHON = r"python(?:3)?(?:\.exe)?"
_GUARD_COMMAND = re.compile(rf"""{_PYTHON}\s+(["']?){re.escape(_GUARD_ARG)}\1""")


def _handler_is_sound(handler: Any, root: Path) -> bool:
    """Verify that the stop-hook declaration invokes the installed research guard."""
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    args = handler.get("args")
    if args == [_GUARD_ARG]:
        matches = re.fullmatch(_PYTHON, command.strip())
    elif args is None or args == []:
        matches = _GUARD_COMMAND.fullmatch(command.strip())
    else:
        return False
    if matches is None:
        return False
    try:
        base = root.resolve()
        target = (base / _GUARD_PATH).resolve()
        return target.is_relative_to(base) and target.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _has_stop_hook(root: Path) -> bool:
    try:
        doc = json.loads((root / HOOKS_FILE).read_text(encoding="utf-8"))
        entries = (doc.get("hooks") or {}).get(HOOK_EVENT)
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(entries, list):
        return False
    return any(
        isinstance(group, dict)
        and isinstance(group.get("hooks"), list)
        and any(_handler_is_sound(h, root) for h in group["hooks"])
        for group in entries
    )


def _declaring_root(provider: dict, roots: Sequence[Path]) -> Optional[Path]:
    for root in roots:
        if _plugin_name(root) == provider.get("plugin") and (root / _belts.DECLARATION_FILE[_belts.SLOT_PRE_PLANNING]).is_file():
            return root
    return None


def readiness(repo_root: Any, *, roots: Optional[Iterable[Path]] = None, defs: Any = None) -> list[str]:
    """The parts still missing, empty when the run block may lift.

    Parts: a resolved pre-planning provider, a resolved end-of-run provider (both with their agent
    installed), and the research guard's `SubagentStop` declaration under a plugin root of the same installed
    package as the pre-planning provider (its declaring root or a sibling under the same parent).
    """
    root_list = [Path(r) for r in (installed_plugin_roots() if roots is None else roots)]
    missing: list[str] = []
    pre: Optional[dict] = None
    for slot, label in ((_belts.SLOT_PRE_PLANNING, "pre-planner"), (_belts.SLOT_END_OF_RUN, "aligner")):
        found = _belts.resolve(slot, repo_root, writes=(), roots=root_list, defs=defs)["providers"]
        ok = [p for p in found if not p.get("missing")]
        if not ok:
            missing.append(label)
        elif slot == _belts.SLOT_PRE_PLANNING:
            pre = ok[0]
    declaring = _declaring_root(pre, root_list) if pre else None
    if declaring is None or not any(
        _has_stop_hook(r) for r in root_list if r == declaring or r.parent == declaring.parent
    ):
        missing.append(f"{HOOK_EVENT} guard")
    return missing


def run_block_refusal(repo_root: Any, *, roots: Optional[Iterable[Path]] = None, defs: Any = None) -> Optional[str]:
    """A one-line refusal naming the missing parts for a UE repo (`is_ue_repo`); `None` for any other repo or once ready.

    A repo that is not a UE repo never reaches `readiness`.
    """
    if not is_ue_repo(repo_root):
        return None
    name = Path(str(repo_root)).name
    parts = readiness(repo_root, roots=roots, defs=defs)
    if not parts:
        return None
    return (
        f"dispatch.emit is blocked for {name} until the UE corpus-check belt is in place; missing: "
        + ", ".join(parts)
    )


RAG_MANDATE = (
    "Unreal Engine repo: you MUST use project-rag (project_symbol, project_semantic_search, the UE corpus tools) "
    "for every Unreal API or engine-behaviour fact before you rely on it; do not answer such a fact from memory."
)


def with_rag_mandate(preamble: Optional[str], repo_root: Any) -> Optional[str]:
    """`preamble` with `RAG_MANDATE` appended when `repo_root` is a UE repo and it is not already there; else unchanged."""
    if repo_root is None or not is_ue_repo(repo_root) or (preamble and RAG_MANDATE in preamble):
        return preamble
    return f"{preamble}\n\n{RAG_MANDATE}" if preamble else RAG_MANDATE
