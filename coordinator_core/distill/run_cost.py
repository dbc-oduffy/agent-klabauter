"""Pure cost model of one distill-harvest run: agent dispatches and agent-read input bytes per phase.

Reads a consumer-shape workflow input (what `distill.workflow_input` emits) plus the files it
names; no LLM, no git, no network. Phases:

- load: 0 when the input carries ``argsInlined`` (the launched shape: engine-inlined Workflow
  args). Unmarked input reports the shard-file base count (one for the manifest, one per batch
  file, one per wiki-slug shard), a comparison figure that ``projected`` does not include.
- scan: one agent per batch.
- synthesis: post-scan clusters, DR-minting and writer batches, priced by the modelled fixed
  term plus a per-topic rate (``distill_scope.synthesis_cost``); topics
  are the count of batches carrying a ``topic`` key, else ``projected_topics`` of the scoped file count;
  tokens and minutes are modelled, not read bytes, so it adds no ``input_bytes_by_phase`` entry.

Lifted run records (``distill_scope.is_lifted_run_record``) have no scan cost: they add only
``record_synthesis_cost``, and a batch holding nothing else dispatches no scan agent.

Scan input bytes per agent = each batch file's bytes (its digest's bytes when the batch carries
``digests[file]``) + the bytes of every guide that agent is told to open (``relevantGuides`` when
the batch carries it, else every wiki guide). The guide term is an UPPER BOUND: it assumes every
listed guide is opened. Live telemetry is the real number; this model compares before/after.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from coordinator_core.distill.launch_args import INLINED_KEY, unchunk
from coordinator_core.distill import manifest_schema as _schema
from coordinator_core.distill.prompt_tier import estimate_tokens
from coordinator_core.ops.distill_scope import (
    is_lifted_run_record,
    projected_cost,
    projected_topics,
    record_synthesis_cost,
    run_fixed_cost,
    synthesis_cost,
)
from coordinator_core.ops.distill_workflow_input import _compact, guide_paths, shard_workflow_input

__all__ = ["project_run_cost", "scoped_files_sha256", "scoped_files"]


def scoped_files(workflow_input: dict[str, Any]) -> list[str]:
    """Every scoped file path across all batches, sorted and de-duplicated."""
    return sorted({f for batch in workflow_input["batches"] for f in batch["files"]})


def scoped_files_sha256(workflow_input: dict[str, Any]) -> str:
    """Order-independent identity of the scoped file set: sha256 over the sorted paths, newline-joined."""
    return hashlib.sha256("\n".join(scoped_files(workflow_input)).encode("utf-8")).hexdigest()


def _size(root: Path, rel: str, missing: list[str]) -> int:
    try:
        return (root / rel).stat().st_size
    except OSError:
        missing.append(rel)
        return 0


def project_run_cost(workflow_input: dict[str, Any], worktree_root: Path) -> dict[str, Any]:
    """Project dispatches and agent-read input bytes per phase for one run over `workflow_input`.

    Returns ``projected`` {agents, tokens, minutes}: the one run projection ``distill_scope.projected_cost``
    prices, which the ``distill.scope`` fit and budget block also read; ``dispatches_by_phase`` {load, scan, synthesis}, ``synthesis_tokens`` and
    ``synthesis_minutes`` (fixed term plus per-topic synthesis),
    ``input_bytes_by_phase`` {load, scan}, ``scan_bytes_split`` {files, guides}, ``scan_prompt_tokens_by_batch`` (bytes/4 per scan agent,
    in batch order), ``max_scan_prompt_tokens``, ``scoped_files_sha256``, and ``unreadable_files`` (paths that did not stat, counted as 0 bytes).
    """
    root = Path(worktree_root)
    inlined = bool(workflow_input.get(INLINED_KEY))
    workflow_input = unchunk(workflow_input)
    manifest, shards = shard_workflow_input(workflow_input)
    batch_files = manifest["batchFiles"]
    shard_files = manifest["slugShardFiles"]
    missing: list[str] = []

    load_bytes = 0 if inlined else len(_compact(manifest).encode("utf-8")) + sum(
        len(_compact(shards[name]).encode("utf-8")) for name in batch_files + shard_files
    )

    all_guides = sorted(set(workflow_input["wikiSlugs"].values()))
    guide_size: dict[str, int] = {}
    file_bytes = 0
    guide_bytes = 0
    prompt_tokens: list[int] = []
    records = 0
    scan_batches = []
    for batch in workflow_input["batches"]:
        scanned = [rel for rel in batch["files"] if not is_lifted_run_record(rel)]
        records += len(batch["files"]) - len(scanned)
        if not scanned:
            continue
        scan_batches.append(batch)
        digests = batch.get("digests") or {}
        batch_file_bytes = sum(_size(root, digests.get(rel, rel), missing) for rel in scanned)
        batch_guide_bytes = 0
        for guide in guide_paths(batch, all_guides):
            if guide not in guide_size:
                guide_size[guide] = _size(root, guide, missing)
            batch_guide_bytes += guide_size[guide]
        file_bytes += batch_file_bytes
        guide_bytes += batch_guide_bytes
        prompt_tokens.append(estimate_tokens(batch_file_bytes + batch_guide_bytes))
    scan_bytes = file_bytes + guide_bytes
    topics = sum(1 for b in scan_batches if "topic" in b) or projected_topics(
        sum(1 for rel in scoped_files(workflow_input) if not is_lifted_run_record(rel))
    )
    synth = synthesis_cost(topics)
    lifted = record_synthesis_cost(records)
    projected = projected_cost(
        run_fixed_cost(),
        topics=topics,
        batches=len(scan_batches),
        scan_bytes=scan_bytes,
        records=records,
    )

    return {
        "projected": {"agents": projected.agents, "tokens": projected.tokens, "minutes": projected.minutes},
        "dispatches_by_phase": {
            "load": 0 if inlined else 1 + len(batch_files) + len(shard_files),
            "scan": len(scan_batches),
            "synthesis": _schema.SYNTHESIS_FIXED_AGENTS + synth.agents + lifted.agents,
        },
        "synthesis_tokens": _schema.SYNTHESIS_FIXED_TOKENS + synth.tokens + lifted.tokens,
        "synthesis_minutes": _schema.SYNTHESIS_FIXED_MINUTES + synth.minutes + lifted.minutes,
        "input_bytes_by_phase": {"load": load_bytes, "scan": scan_bytes},
        "scan_bytes_split": {"files": file_bytes, "guides": guide_bytes},
        "scan_prompt_tokens_by_batch": prompt_tokens,
        "max_scan_prompt_tokens": max(prompt_tokens, default=0),
        "scoped_files_sha256": scoped_files_sha256(workflow_input),
        "unreadable_files": sorted(set(missing)),
    }
