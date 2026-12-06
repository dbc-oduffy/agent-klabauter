"""Own-path attribution of a red: does a failing node belong to the run's footprint, or does its failure
text name only paths outside it (a peer's dirt)? Shared by the land_run targeted retest and the review
reverify so the two never diverge. Pure text matching over captured output; no spawn."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

KIND_OWN = "own"
KIND_FOREIGN = "foreign"
KIND_FOREIGN_LIVE_EDITED = "foreign-live-edited"


@dataclass(frozen=True)
class RedAttribution:
    """Who a red belongs to: ``kind`` is ``own`` (the node's file or the code under it is in the run's
    writes), ``foreign-live-edited`` (the test file is uncommitted in another live run's footprint;
    ``holder_run`` names it) or ``foreign``. Every kind is the run's to fix; the kind only picks
    retest-first and wait-for-holder."""

    kind: str
    holder_run: Optional[str] = None


def _imported_paths(root: Path, test_rel: str) -> set[str]:
    """Repo-relative ``.py`` paths a test file imports (``import a.b`` / ``from a.b import c``) that exist under ``root``."""
    try:
        tree = ast.parse((Path(root) / test_rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return set()
    mods: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            mods.add(n.module)
            mods.update(f"{n.module}.{a.name}" for a in n.names)
    out: set[str] = set()
    for m in mods:
        rel = m.replace(".", "/")
        for cand in (f"{rel}.py", f"{rel}/__init__.py"):
            if (Path(root) / cand).is_file():
                out.add(cand)
    return out


def attribute(root: Path, run_id: str, node_id: str, run_writes: Sequence[str]) -> RedAttribution:
    """Attribute the failing ``node_id`` for ``run_id``: ``own`` when its test file, or a module that file
    imports, is in ``run_writes`` (a directory entry covers what is under it); else ``foreign-live-edited``
    when ``co_tenant_owner.owner_of`` names another live run holding the test file uncommitted (a halted or
    ended holder is not live); else ``foreign``. Reads only; spawns nothing beyond ``owner_of``'s reads."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    writes = [w.rstrip("/") for w in _posix(run_writes)]
    test_rel = node_id.replace("\\", "/").split("::")[0]

    def _covered(path: str) -> bool:
        return any(path == w or path.startswith(w + "/") for w in writes)

    if test_rel and (_covered(test_rel) or any(_covered(p) for p in _imported_paths(root, test_rel))):
        return RedAttribution(KIND_OWN)
    if test_rel:
        holder = co_tenant_owner.owner_of(Path(root), test_rel, exclude_run_id=run_id).get("run_id")
        if holder:
            return RedAttribution(KIND_FOREIGN_LIVE_EDITED, holder)
    return RedAttribution(KIND_FOREIGN)


def _posix(paths: Sequence[str]) -> list[str]:
    return [str(p).replace("\\", "/") for p in paths if p]


def _names_any(body: str, own_paths: Sequence[str]) -> bool:
    text = body.replace("\\", "/")
    return any(p in text for p in own_paths)


def names_own_path(log_text: str, nodes: Sequence[str], write_set: Sequence[str]) -> set[str]:
    """The ``nodes`` whose failure text in ``log_text`` (their ``___ name ___`` section, else the
    ``FAILED``/``ERROR`` summary line) names a ``write_set`` path, or that sit in a ``write_set`` test
    file: the run's own red, not a peer's dirt."""
    own_paths = _posix(write_set)
    if not nodes or not own_paths:
        return set()
    text = log_text.replace("\\", "/")
    out: set[str] = set()
    for node in nodes:
        if node.split("::")[0] in own_paths:
            out.add(node)
            continue
        name = re.escape(re.split(r"\[", node.split("::")[-1])[0])
        section = re.search(
            rf"^_{{2,}} (?:\S+\.)?{name}(?:\[.*?\])? _{{2,}}$(.*?)(?=^_{{2,}} .+ _{{2,}}$|^={{3,}} )",
            text, flags=re.MULTILINE | re.DOTALL,
        )
        body = section.group(1) if section else "".join(
            ln for ln in text.splitlines(keepends=True) if ln.startswith(("FAILED ", "ERROR ")) and node in ln
        )
        if any(p in body for p in own_paths):
            out.add(node)
    return out


def names_own_path_in_output(
    output: Mapping[str, str] | None, nodes: Sequence[str], write_set: Sequence[str],
) -> set[str]:
    """As ``names_own_path`` for per-node failure text (``{node id: text}``): a node in a ``write_set``
    test file, or whose own text names a ``write_set`` path, is the run's own red."""
    own_paths = _posix(write_set)
    if not nodes or not own_paths:
        return set()
    return {
        n for n in nodes
        if n.split("::")[0].replace("\\", "/") in own_paths or _names_any(str((output or {}).get(n) or ""), own_paths)
    }
