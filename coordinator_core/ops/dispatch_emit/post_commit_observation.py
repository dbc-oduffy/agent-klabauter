"""Typed post-commit observation over the existing ``post_land_proof`` owed-leg records.

An observation is a ``state/owed-legs/<run_id>--<row>-post-land-proof.yaml`` record whose
``landed_sha`` (full hex) and optional ``landed_tree`` the landing writes. It stays open until a
receipt measured against that SHA and its tree is verified and written into the same record
(``status: discharged``). No second store.

Invariants:
  - ``open_observations`` with a ``run_id`` globs the ``<run_id>--`` filename prefix; it never
    parses the rest of the corpus.
  - ``verify_receipt`` and ``discharge`` fail closed: a git failure, an unreadable record or an
    observation with no landed SHA refuses.
  - A receipt for another SHA, another tree, or output that only claims DEFERRED/unmeasured is
    refused and the record is left untouched.
"""
from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.owed_leg_queue import OWED_LEGS_DIR, POST_LAND_PROOF_KIND, slug

DISCHARGED = "discharged"

_FULL_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_WORD = re.compile(r"[a-z]+")
# A deferral word with no digit anywhere in the output is a deferral claim, not a measurement.
DEFERRAL = re.compile(r"\b(?:deferred|defer|unmeasured|pending|tbd|unverified|skipped|awaiting)\b|not\s+measured", re.IGNORECASE)
# Words a claim of non-measurement is made of; output built only from these measured nothing.
_NO_EVIDENCE_WORDS = frozenset({
    "deferred", "defer", "unmeasured", "not", "measured", "pending", "tbd", "todo", "n", "a", "na", "none",
    "yet", "later", "will", "be", "is", "to", "the", "this", "row", "awaiting", "owed", "unverified",
    "no", "output", "evidence", "proof", "observation", "observed", "skipped",
})


@dataclass(frozen=True)
class Observation:
    """An open or discharged post-land proof: ``observation_id`` is the record's file stem."""

    observation_id: str
    run_id: str
    row_id: str
    landed_sha: str
    landed_tree: str
    recheck: str
    status: str
    path: Path = field(compare=False)


@dataclass(frozen=True)
class Receipt:
    """A measurement claim: the SHA and tree measured, the command run, its output and the host."""

    observation_id: str
    measured_sha: str
    measured_tree: str
    command: str
    output: str
    host: str = ""


def _git(root: Path, args: list[str]) -> Any:
    from coordinator_core.git_scope import scoped_git_env

    return run_git(["-C", str(root), *args], env=scoped_git_env())


def _load(path: Path) -> Optional[dict]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return loaded if isinstance(loaded, dict) and isinstance(loaded.get("id"), str) else None


def _observation(path: Path, record: dict) -> Optional[Observation]:
    if record.get("kind") != POST_LAND_PROOF_KIND:
        return None
    return Observation(
        observation_id=path.stem,
        run_id=str(record.get("run_id") or ""),
        row_id=str(record["id"]),
        landed_sha=str(record.get("landed_sha") or "").strip().lower(),
        landed_tree=str(record.get("landed_tree") or "").strip().lower(),
        recheck=str(record.get("recheck") or ""),
        status=str(record.get("status") or "open"),
        path=path,
    )


def _observations(root: Path, run_id: Optional[str], *, include_discharged: bool) -> list[Observation]:
    directory = Path(root) / OWED_LEGS_DIR
    pattern = f"{slug(run_id)}--*.yaml" if run_id else "*.yaml"
    try:
        files = sorted(directory.glob(pattern))
    except OSError:
        return []
    out: list[Observation] = []
    for path in files:
        record = _load(path)
        obs = _observation(path, record) if record else None
        if obs is not None and run_id and obs.run_id != run_id:
            continue
        if obs is not None and (include_discharged or obs.status != DISCHARGED):
            out.append(obs)
    return out


def open_observations(root: Path, run_id: Optional[str] = None) -> list[Observation]:
    """Every undischarged ``post_land_proof`` observation, sorted by file name; ``run_id`` restricts
    the read to that run's ``<run_id>--`` files. An observation with no ``landed_sha`` yet is open."""
    return _observations(root, run_id, include_discharged=False)


def all_observations(root: Path, run_id: Optional[str] = None) -> list[Observation]:
    """Every ``post_land_proof`` observation, discharged or not, sorted by file name."""
    return _observations(root, run_id, include_discharged=True)


def open_observation(root: Path, run_id: str, row_id: str) -> Optional[Observation]:
    """The undischarged observation of ``row_id`` in ``run_id`` (the SHA that must be measured is its
    ``landed_sha``), or None."""
    for obs in open_observations(root, run_id):
        if obs.row_id in (row_id, f"{row_id}-post-land-proof"):
            return obs
    return None


_DEFERRAL_COUNT = re.compile(r"\b(?:deferred|defer|unmeasured|pending|tbd|unverified|skipped|awaiting)\b[\s:=]*\d+", re.IGNORECASE)


def _has_measured_digit(output: str) -> bool:
    """True when a digit remains after dropping counts a deferral word owns ("pending 1")."""
    return bool(re.search(r"\d", _DEFERRAL_COUNT.sub(" ", output)))


def no_evidence(output: str) -> bool:
    words = _WORD.findall(output.lower())
    return not words or all(w in _NO_EVIDENCE_WORDS for w in words)


def tree_of(root: Path, sha: str) -> Optional[str]:
    res = _git(root, ["rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"])
    if res.timed_out or res.returncode != 0:
        return None
    tree = (res.stdout or "").strip().lower()
    return tree if _FULL_SHA.match(tree) else None


def verify_receipt(root: Path, obs: Observation, receipt: Receipt) -> Optional[str]:
    """None when ``receipt`` is a valid measurement of ``obs``'s landed bytes, else the refusal text.
    Checks, in order: the observation is open and has a full landed SHA; the receipt names it; the
    measured SHA equals the landed SHA; the measurement carries a command and real output; the
    measured tree equals ``git rev-parse <landed_sha>^{tree}`` (one spawn; failure refuses)."""
    if obs.status == DISCHARGED:
        return f"observation {obs.observation_id} is already discharged"
    if not _FULL_SHA.match(obs.landed_sha):
        return f"observation {obs.observation_id} has no landed sha recorded; nothing to measure against"
    if receipt.observation_id != obs.observation_id:
        return f"receipt names observation {receipt.observation_id!r}, not {obs.observation_id!r}"
    measured = receipt.measured_sha.strip().lower()
    if measured != obs.landed_sha:
        return f"stale or foreign sha: measured {measured[:12] or '(none)'} but the landed sha is {obs.landed_sha[:12]}"
    if not receipt.command.strip():
        return "receipt carries no command"
    if no_evidence(receipt.output) or (DEFERRAL.search(receipt.output) and not _has_measured_digit(receipt.output)):
        return "receipt output is empty or only claims DEFERRED/unmeasured; measure the landed bytes"
    tree = tree_of(root, obs.landed_sha)
    if tree is None:
        return f"cannot resolve the tree of {obs.landed_sha[:12]} (git failed); refusing"
    if obs.landed_tree and obs.landed_tree != tree:
        return f"observation record tree {obs.landed_tree[:12]} does not match git tree {tree[:12]}"
    if receipt.measured_tree.strip().lower() != tree:
        return f"measured on other bytes: tree {receipt.measured_tree.strip()[:12] or '(none)'} but {obs.landed_sha[:12]} has tree {tree[:12]}"
    return None


def discharge(root: Path, receipt: Receipt) -> Optional[str]:
    """Verify ``receipt`` against its open observation and, when valid, write the receipt and
    ``status: discharged`` into the same record. Returns None on discharge, else the refusal text
    (the record is left untouched)."""
    match = next((o for o in open_observations(root) if o.observation_id == receipt.observation_id), None)
    if match is None:
        return f"no open observation {receipt.observation_id!r}"
    refusal = verify_receipt(root, match, receipt)
    if refusal:
        return refusal
    record = _load(match.path)
    if record is None:
        return f"observation record {match.path.name} is unreadable; refusing"
    record["status"] = DISCHARGED
    record["discharged"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record["receipt"] = {
        "measured_sha": receipt.measured_sha.strip().lower(),
        "measured_tree": receipt.measured_tree.strip().lower(),
        "command": receipt.command,
        "output": receipt.output,
        "host": receipt.host,
    }
    try:
        fd, staging = tempfile.mkstemp(dir=match.path.parent, prefix=match.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                yaml.safe_dump(record, handle, sort_keys=False, allow_unicode=True)
            os.replace(staging, match.path)
        except BaseException:
            Path(staging).unlink(missing_ok=True)
            raise
    except OSError as exc:
        return f"cannot write the receipt into {match.path.name}: {exc}"
    return None
