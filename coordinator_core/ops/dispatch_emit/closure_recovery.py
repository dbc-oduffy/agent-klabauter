"""Positive landed evidence for a halted run, read before an emit refusal stands.

`closure_evidence(root, run_id)` reads only the bound run's record dir, its plan's gated rows'
receipts and its chain predecessors. It spawns nothing; `predecessor_landed` spawns one
`git merge-base --is-ancestor`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

_ROW_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_RECEIPT_KEYS = ("receipt", "receipt_slug", "closure_key")
_LANDED_DISPOSITIONS = ("coded", "delivered_elsewhere")


@dataclass(frozen=True)
class ClosureEvidence:
    """What is on disk for one halted run. Every field is empty for a run with no evidence.

    `em_notes`: each note of the run's `notes.jsonl`. `cleared_gate_receipts`: receipt slugs of the
    plan's external gates whose receipt exists. `landed_predecessors`: chain predecessors recorded
    landed (ancestry of the sha is `predecessor_landed`'s check, not made here). `landed_rows`: `(row id, landing sha)` pairs."""

    em_notes: tuple = ()
    cleared_gate_receipts: tuple = ()
    landed_predecessors: tuple = ()
    landed_rows: tuple = ()


def run_landed_sha(root: Path, run_id: str) -> Optional[str]:
    """The sha `run_id` landed at per its halt marker or sibling status, else None."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    if not safe_id(run_id):
        return None
    try:
        marker = halted_run.read_strict_run(ask_contract.record_dir(root, run_id))
    except (ValueError, halted_run.UnreadableHaltRecord):
        marker = None
    if marker is not None and marker.get("status") == halted_run.STATUS_LANDED:
        sha = marker.get("sha")
        return sha if isinstance(sha, str) and sha else None
    try:
        status = json.loads((root / contract.status_rel(run_id)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(status, dict) and status.get("status") == contract.STATUS_LANDED:
        sha = status.get("sha")
        return sha if isinstance(sha, str) and sha else None
    return None


def _record_dir(root: Path, run_id: str) -> Optional[Path]:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract

    if not safe_id(run_id):
        return None
    try:
        return ask_contract.record_dir(root, run_id)
    except ValueError:
        return None


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_notes(record_dir: Path) -> tuple:
    try:
        lines = (record_dir / "notes.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    notes: list = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        text = entry.get("note") if isinstance(entry, dict) else None
        if isinstance(text, str) and text.strip():
            notes.append(text)
    return tuple(notes)


def _plan_rel(root: Path, record_dir: Path) -> Optional[str]:
    """The run's plan: its resume record's `resume_plan_rel`, else its sizing's `plan`."""
    resume = _read_json(record_dir / "resume.json") or {}
    rel = resume.get("resume_plan_rel")
    if isinstance(rel, str) and rel:
        return rel
    run = _read_json(record_dir / "run.json") or {}
    sizing_rel = run.get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel:
        return None
    from coordinator_core.frontmatter.yaml_load import safe_load

    try:
        sizing = safe_load((root / sizing_rel).read_text(encoding="utf-8"))
    except Exception:
        return None
    plan = sizing.get("plan") if isinstance(sizing, dict) else None
    return plan if isinstance(plan, str) and plan else None


def _plan_documents(root: Path, plan_rel: str) -> tuple:
    """`(frontmatter mapping, spine rows)` of the plan; `({}, [])` when unreadable."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.frontmatter.yaml_load import safe_load

    try:
        text = (root / plan_rel).read_text(encoding="utf-8")
    except OSError:
        return {}, []
    front: dict = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end > 0:
            try:
                loaded = safe_load(text[3:end])
            except Exception:
                loaded = None
            front = loaded if isinstance(loaded, dict) else {}
    rows: list = []
    located = locate_fenced_block(text)
    if located.status == LocateStatus.LOCATED:
        try:
            loaded = safe_load(located.body)
        except Exception:
            loaded = None
        rows = [r for r in loaded if isinstance(r, dict)] if isinstance(loaded, list) else []
    return front, rows


def _gate_slugs(raw_gate: object) -> list:
    """Receipt slugs a gate names: a string gate is itself a slug; a mapping names one under
    `receipt` (slug or `.../<slug>.md` path), `receipt_slug` or a string `closure_key`."""
    from coordinator_core.ops._path_guard import safe_id

    candidates: list = []
    if isinstance(raw_gate, str):
        candidates.append(raw_gate)
    elif isinstance(raw_gate, Mapping):
        candidates.extend(raw_gate.get(k) for k in _RECEIPT_KEYS)
    slugs: list = []
    for value in candidates:
        if not isinstance(value, str) or not value.strip():
            continue
        name = value.strip().replace("\\", "/").rsplit("/", 1)[-1]
        slug = name[:-3] if name.endswith(".md") else name
        if safe_id(slug) and slug not in slugs:
            slugs.append(slug)
    return slugs


def gate_cleared_by_receipt(raw_gate: object, root: Path) -> bool:
    """True when `raw_gate` names a receipt slug whose sender-side receipt exists under `root`.

    A gate naming no slug, or whose receipt is absent, stays uncleared."""
    from coordinator_core.ops.dispatch_emit.memo_rows import memo_receipt_exists

    return any(memo_receipt_exists(Path(root), slug) for slug in _gate_slugs(raw_gate))


def _plan_gates(front: Mapping, rows: Sequence) -> list:
    gates: list = []
    for holder in (front, *rows):
        listed = holder.get("external_gate")
        if isinstance(listed, list):
            gates.extend(listed)
    return gates


def _cleared_receipts(root: Path, plan_rel: Optional[str]) -> tuple:
    if not plan_rel:
        return ()
    front, rows = _plan_documents(root, plan_rel)
    found: list = []
    for gate in _plan_gates(front, rows):
        if not gate_cleared_by_receipt(gate, root):
            continue
        for slug in _gate_slugs(gate):
            if slug not in found:
                found.append(slug)
    return tuple(found)


def predecessor_landed(root: Path, run_id: str) -> Optional[str]:
    """The sha `run_id` landed at when its `halted.json` at HEAD reads landed at an ancestor of HEAD, else None.

    Delegates to `sibling_hold.landed_marker_head`: an uncommitted, worktree-only or non-ancestor marker earns no credit."""
    from coordinator_core.ops.dispatch_emit import sibling_hold

    return sibling_hold.landed_marker_head(Path(root), run_id)


def _chain_predecessors(record_dir: Path, run_id: str) -> tuple:
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    data = _read_json(record_dir / "parent.json")
    if not data:
        return ()
    try:
        parent = contract.ParentRecord.from_json(data)
    except (ValueError, KeyError, TypeError):
        return ()
    for run in parent.runs:
        if run.run_id == run_id:
            return tuple(run.after)
    return ()


def rows_landed_at(root: Path, run_id: str) -> dict:
    """`{row id: landing sha}` for the run's plan rows already `coded` (or `delivered_elsewhere`) at a sha.

    Limited to the run's own manifest rows when its manifest lists any."""
    record_dir = _record_dir(root, run_id)
    if record_dir is None:
        return {}
    plan_rel = _plan_rel(root, record_dir)
    if not plan_rel:
        return {}
    _front, rows = _plan_documents(root, plan_rel)
    manifest = _read_json(record_dir / "manifest.json") or {}
    own = {str(r.get("id")) for r in manifest.get("rows", []) if isinstance(r, dict)} if isinstance(
        manifest.get("rows"), list) else set()
    landed: dict = {}
    for row in rows:
        rid, ref = str(row.get("id")), row.get("disposition_ref")
        if row.get("disposition") not in _LANDED_DISPOSITIONS or not isinstance(ref, str) or not ref:
            continue
        if own and rid not in own:
            continue
        landed[rid] = ref
    return landed


def closure_evidence(root: Path, run_id: str) -> ClosureEvidence:
    """The positive landed evidence on disk for `run_id`; spawns nothing, never raises on a missing record."""
    root = Path(root)
    record_dir = _record_dir(root, run_id)
    if record_dir is None:
        return ClosureEvidence()
    predecessors = tuple(p for p in _chain_predecessors(record_dir, run_id) if run_landed_sha(root, p))
    return ClosureEvidence(
        em_notes=_read_notes(record_dir),
        cleared_gate_receipts=_cleared_receipts(root, _plan_rel(root, record_dir)),
        landed_predecessors=predecessors,
        landed_rows=tuple(sorted(rows_landed_at(root, run_id).items())),
    )


def owed_rows(evidence: ClosureEvidence, incomplete: Sequence[str]) -> tuple:
    """`incomplete` minus the landed rows, narrowed to the row ids an EM note names (when any is named)."""
    landed = {rid for rid, _sha in evidence.landed_rows}
    remaining = [r for r in incomplete if r not in landed]
    named = {t.rstrip("._-") for note in evidence.em_notes for t in _ROW_TOKEN.findall(note)}
    narrowed = [r for r in remaining if r in named]
    return tuple(narrowed or remaining)
