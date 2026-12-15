"""gate -- spawn-free provenance check over commits, for the review, sizing.ship and close gates.

``refusal_for_shas`` lists the paths each commit changed by reading git objects in-process, picks the
derived artifacts among them (``artifact_globs``), and runs ``resolve.check_artifact`` against HEAD:
durable inputs from the closed source list, and a reproduction receipt that matches. It never rebuilds
and never spawns; only ``provenance.verify`` rebuilds. A determinate finding is ``refusal``; a check that
could not run (no config, unreadable objects) is ``note`` and allows, saying so (DR-402).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.git import git_objects
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_state import head_blobs
from coordinator_core.provenance.contract import (
    MANIFEST_SUFFIX, RECEIPT_SUFFIX, Config, ContractError, SettingsResolver, load_config,
)
from coordinator_core.provenance.resolve import check_artifact

_LOG = logging.getLogger(__name__)

_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_TREE_MODE = "40000"


@dataclass(frozen=True)
class GateOutcome:
    """``refusal`` is the determinate refusal text (None to admit); ``note`` says why the check was
    inert or partial. Both empty means the check ran and found nothing."""

    refusal: Optional[str] = None
    note: str = ""
    inert: bool = False


def _tree_entries(common: Path, sha: str) -> dict[str, tuple[str, str]]:
    obj = git_objects.read_object(common, sha)
    if obj is None or obj[0] != "tree":
        raise OSError(f"tree {sha} unreadable")
    data, pos, out = obj[1], 0, {}
    while pos < len(data):
        sp = data.index(b" ", pos)
        nul = data.index(b"\x00", sp)
        width = 20 if len(sha) == 40 else 32
        out[data[sp + 1:nul].decode("utf-8", "surrogateescape")] = (
            data[pos:sp].decode("ascii"), data[nul + 1:nul + 1 + width].hex(),
        )
        pos = nul + 1 + width
    return out


def _commit_tree_and_parent(common: Path, sha: str) -> tuple[str, Optional[str]]:
    obj = git_objects.read_object(common, sha)
    if obj is None or obj[0] != "commit":
        raise OSError(f"commit {sha} unreadable")
    tree, parent = "", None
    for line in obj[1].split(b"\n\n", 1)[0].split(b"\n"):
        if line.startswith(b"tree "):
            tree = line[5:].decode("ascii")
        elif line.startswith(b"parent ") and parent is None:
            parent = line[7:].decode("ascii")
    if not tree:
        raise OSError(f"commit {sha} has no tree")
    return tree, parent


def _diff(common: Path, old: Optional[str], new: str, prefix: str, out: set[str]) -> None:
    before = _tree_entries(common, old) if old else {}
    for name, (mode, sha) in _tree_entries(common, new).items():
        prev = before.get(name)
        if prev == (mode, sha):
            continue
        if mode == _TREE_MODE:
            _diff(common, prev[1] if prev and prev[0] == _TREE_MODE else None, sha, f"{prefix}{name}/", out)
        else:
            out.add(prefix + name)


def paths_changed_by(root: Path, sha: str) -> set[str]:
    """Paths added or modified by commit ``sha`` against its first parent, read in-process.
    Raises ``OSError`` when the commit or a tree it needs is unreadable."""
    if not _SHA.match(sha):
        raise OSError(f"{sha!r} is not a full commit sha")
    common = resolve_git_common_dir(Path(root))
    tree, parent = _commit_tree_and_parent(common, sha)
    base = _commit_tree_and_parent(common, parent)[0] if parent else None
    out: set[str] = set()
    _diff(common, base, tree, "", out)
    return out


def _artifact_of(path: str) -> str:
    for suffix in (RECEIPT_SUFFIX, MANIFEST_SUFFIX):
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


def refusal_for_paths(
    root: Path, paths: Iterable[str], resolver: Optional[SettingsResolver] = None, *, cfg: Optional[Config] = None,
) -> GateOutcome:
    """Check every derived artifact among ``paths`` (an artifact, its manifest or its receipt) at HEAD."""
    root = Path(root)
    try:
        cfg = cfg or load_config(root, resolver)
    except ContractError as exc:
        return GateOutcome(refusal=f"derived artifact check refused: {exc.to_verdict().render()}")
    except Exception as exc:  # noqa: BLE001 -- DR-402: a guard that cannot run allows, and says so.
        return GateOutcome(note=f"could-not-run: derived-artifact config unreadable ({exc})")
    if cfg.inert:
        return GateOutcome(note=cfg.note, inert=True)
    try:
        candidates = sorted({_artifact_of(p) for p in paths if cfg.is_artifact(_artifact_of(p))})
        present = head_blobs(root, candidates)
        lines: list[str] = []
        for artifact in (a for a in candidates if a in present):
            verdict = check_artifact(root, artifact, {}, cfg)
            lines.extend(f"{artifact}: {r.render()}" for r in verdict.reasons)
    except Exception as exc:  # noqa: BLE001 -- DR-402.
        _LOG.warning("derived-artifact gate did not run: %s", exc)
        return GateOutcome(note=f"could-not-run: derived-artifact check failed ({exc})")
    if not lines:
        return GateOutcome()
    return GateOutcome(refusal="derived artifact does not reproduce from durable inputs: " + "; ".join(lines))


def refusal_for_shas(
    root: Path, shas: Iterable[str], resolver: Optional[SettingsResolver] = None,
) -> GateOutcome:
    """Check the derived artifacts the commits ``shas`` changed. A sha that cannot be read here is
    skipped and named in ``note``; the readable ones still decide."""
    root = Path(root)
    try:
        cfg = load_config(root, resolver)
    except ContractError as exc:
        return GateOutcome(refusal=f"derived artifact check refused: {exc.to_verdict().render()}")
    except Exception as exc:  # noqa: BLE001 -- DR-402.
        return GateOutcome(note=f"could-not-run: derived-artifact config unreadable ({exc})")
    if cfg.inert:
        return GateOutcome(note=cfg.note, inert=True)
    changed: set[str] = set()
    unread: list[str] = []
    for sha in dict.fromkeys(s for s in shas if isinstance(s, str) and s):
        try:
            changed |= paths_changed_by(root, sha)
        except (OSError, ValueError) as exc:
            _LOG.warning("derived-artifact gate could not read %s: %s", sha, exc)
            unread.append(sha[:12])
    outcome = refusal_for_paths(root, changed, resolver, cfg=cfg)
    if unread:
        said = f"could-not-run for {len(unread)} unreadable commit(s): {', '.join(unread)}"
        return GateOutcome(outcome.refusal, f"{outcome.note}; {said}" if outcome.note else said)
    return outcome


__all__ = ["GateOutcome", "paths_changed_by", "refusal_for_paths", "refusal_for_shas"]
