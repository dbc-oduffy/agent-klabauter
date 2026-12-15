"""edges -- consumes-edge check fired when a commit touches a roster or a manifest-named path.

Edges are the ``consumes`` lists of the repo's provenance manifests: ``this artifact consumes
<producer>'s <output>``. ``consumes_edge_findings`` re-resolves every edge against the next tree
(staged over HEAD) when the staged set touches a declared roster or any path a manifest names;
``edges_index`` lists every recorded edge for the verify op. Spawns nothing.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.provenance.contract import (
    EDGE_BROKEN, MANIFEST_SUFFIX, Config, ContractError, Manifest, Reason, SettingsResolver,
    load_config, parse_manifest,
)
from coordinator_core.provenance.resolve import TreeBlobs, normalize_digest, sha256_digest

_LOG = logging.getLogger(__name__)


def _manifest_artifacts(root: Path, cfg: Config, assembled: Mapping[str, object]) -> list[str]:
    """Artifact paths that carry a manifest in the worktree or in the staged set."""
    found: dict[str, None] = {}
    for pattern in cfg.artifact_globs:
        for hit in root.glob(pattern + MANIFEST_SUFFIX):
            if hit.is_file():
                found[hit.relative_to(root).as_posix()[: -len(MANIFEST_SUFFIX)]] = None
    for rel in assembled:
        if rel.endswith(MANIFEST_SUFFIX) and cfg.is_artifact(rel[: -len(MANIFEST_SUFFIX)]):
            found[rel[: -len(MANIFEST_SUFFIX)]] = None
    return sorted(found)


def _load_manifests(root: Path, cfg: Config, assembled: Mapping[str, object]) -> dict[str, Manifest]:
    blobs = TreeBlobs(root, assembled)
    out: dict[str, Manifest] = {}
    for artifact in _manifest_artifacts(root, cfg, assembled):
        try:
            data = blobs.read(artifact + MANIFEST_SUFFIX)
            if data is not None:
                out[artifact] = parse_manifest(json.loads(data.decode("utf-8")))
        except (ContractError, ValueError) as exc:
            _LOG.warning("edge check skipped unreadable manifest for %s: %s", artifact, exc)
    return out


def _named_paths(artifact: str, manifest: Manifest) -> set[str]:
    paths = {artifact, artifact + MANIFEST_SUFFIX}
    paths.update(i.path for i in manifest.inputs if i.path)
    paths.update(e.output for e in manifest.consumes if e.output)
    return paths


def _roster_names(text: str) -> set[str]:
    try:
        data: Any = json.loads(text)
    except ValueError:
        return set()
    names: set[str] = set()
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            names.add(item)
        elif isinstance(item, dict):
            names.update(k for k in item if isinstance(k, str))
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return names


def _in_roster(text: str, producer: str) -> bool:
    names = _roster_names(text)
    if names:
        return producer in names
    return re.search(r"(?<![\w.\-])" + re.escape(producer) + r"(?![\w.\-])", text) is not None


def edges_index(
    root: Path, resolver: Optional[SettingsResolver] = None, assembled: Optional[Mapping[str, object]] = None,
) -> list[dict[str, str]]:
    """Every recorded edge as ``{consumer, producer, roster, output}``, sorted; empty when the repo has no config."""
    root = Path(root)
    cfg = load_config(root, resolver)
    if cfg.inert:
        return []
    manifests = _load_manifests(root, cfg, assembled or {})
    rows = [
        {"consumer": a, "producer": e.producer, "roster": e.roster, "output": e.output}
        for a, m in manifests.items() for e in m.consumes
    ]
    return sorted(rows, key=lambda r: (r["consumer"], r["producer"], r["roster"], r["output"]))


def consumes_edge_findings(
    root: Path, assembled: Mapping[str, object], resolver: Optional[SettingsResolver] = None,
) -> list[str]:
    """``edge-broken`` finding lines for the next tree; empty when nothing the commit stages is a
    roster or a manifest-named path, when the repo has no config, or on a plumbing failure
    (logged, DR-402). Each line names the consumer artifact and the producer."""
    root = Path(root)
    try:
        cfg = load_config(root, resolver)
        if cfg.inert:
            return []
        manifests = _load_manifests(root, cfg, assembled)
        staged = {p for p, e in assembled.items() if p}
        watched = set(cfg.rosters)
        for artifact, manifest in manifests.items():
            watched |= _named_paths(artifact, manifest)
        if not staged & watched:
            return []
        blobs = TreeBlobs(root, assembled)
        findings: list[str] = []
        for artifact, manifest in sorted(manifests.items()):
            for edge in manifest.consumes:
                roster = blobs.read(edge.roster)
                if roster is None or not _in_roster(roster.decode("utf-8", errors="replace"), edge.producer):
                    findings.append(Reason(
                        EDGE_BROKEN, artifact,
                        f"consumes {edge.producer}'s output but {edge.producer} is not in roster {edge.roster}",
                    ).render())
                if not edge.output:
                    continue
                recorded = next((i for i in manifest.inputs if i.path == edge.output), None)
                if recorded is None:
                    continue
                current = blobs.read(edge.output)
                if current is None:
                    findings.append(Reason(
                        EDGE_BROKEN, artifact, f"consumes {edge.producer}'s output {edge.output}, which is missing",
                    ).render())
                elif normalize_digest(recorded.digest) != sha256_digest(current):
                    findings.append(Reason(
                        EDGE_BROKEN, artifact,
                        f"consumes {edge.producer}'s output {edge.output}, whose bytes drifted from the "
                        "digest the consumer manifest recorded; re-stamp the manifest in this commit",
                    ).render())
        return findings
    except ContractError as exc:
        return [exc.to_verdict().render()]
    except Exception as exc:  # noqa: BLE001 -- DR-402: a guard that cannot run allows, and says so.
        _LOG.warning("consumes-edge check did not run: %s", exc)
        return []


__all__ = ["consumes_edge_findings", "edges_index"]
