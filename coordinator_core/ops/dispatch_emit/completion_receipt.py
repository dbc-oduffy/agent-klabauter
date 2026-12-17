"""
coordinator_core.ops.dispatch_emit.completion_receipt -- the run-end receipt builder.

Purpose: § Design D2-D4 of docs/plans/2026-10-01-completion-receipts.md. Composes one
CompletionReceipt (frontmatter + prose) per baton a concluding execute-plan, warp or mise
run claimed, and writes them for ``dispatch.land_run`` to fold into its single
commit. Pure-ish: reads claims, plans, batons, sizings and the emitted-script sidecar from
disk; spawns no subprocess.

Negative-spec:
  - Never writes ``commit_range.head``: a file cannot name the commit that contains it;
    readers recover it with ``store.introducing_commits``.
  - Never copies ``source_rows_by_plan`` / ``MINTED_SPINE_ORIGIN``; they are imported.
  - Never decides ``agent-delivered`` itself: ``verdict.judge_verdict`` does.
  - An empty ``build_run_receipts`` result means the run could not be tied to any baton or
    deliverable (``receipt_coverage: "unidentified"``); it is not an error.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

import yaml

from coordinator_core.completion_receipts.model import (
    TSHIRTS,
    mint_receipt_id,
    receipt_rel_path,
)
from coordinator_core.completion_receipts.store import write_receipt
from coordinator_core.completion_receipts.verdict import judge_verdict, mint_refusal
from coordinator_core.execute_plan_assemble.row_spans import _row_disposition
from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.session import record_homes
from coordinator_core.ops.dispatch_emit.commit_request import (
    plan_deliverable_id,
    valid_deliverable_id,
)
from coordinator_core.ops.dispatch_emit.ask_contract import SPINE_SUFFIX
from coordinator_core.ops.dispatch_emit.plan_row_coding import MINTED_SPINE_ORIGIN, source_rows_by_plan
from coordinator_core.ops.dispatch_emit.worktree_snapshot import read_rel

_DERIVATION = "dispatch.land_run"
_HANDOFF_CLASS = "handoff-claims"


def _fm(worktree_root: Path, rel: Optional[str]) -> dict:
    """Frontmatter mapping of a repo-relative file; ``{}`` when absent or unparseable."""
    if not rel:
        return {}
    text = read_rel(worktree_root, rel)
    split = split_frontmatter(text.replace("\r\n", "\n")) if text is not None else None
    if split is None:
        return {}
    try:
        doc = yaml.safe_load(split.fm_text)
    except yaml.YAMLError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _iso(value: Any) -> Optional[str]:
    """An ISO timestamp with an explicit UTC designator, or ``None``."""
    text = _str(value)
    if text is None or not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", text):
        return None
    return text if re.search(r"(Z|[+-]\d{2}:?\d{2})$", text) else text + "Z"


def _repo_key(worktree_root: Path) -> str:
    return re.sub(r"[^a-z0-9]+", "_", Path(worktree_root).resolve().name.lower()).strip("_")


def _estimate(worktree_root: Path, sizing_rel: Optional[str]) -> Optional[str]:
    estimate = _fm_sizing(worktree_root, sizing_rel).get("estimate")
    tshirt = estimate.get("tshirt") if isinstance(estimate, dict) else None
    return tshirt if tshirt in TSHIRTS else None


def _count_session_dispatches(agents_file: Path):
    """``(agent_dispatches, opus_dispatches)`` of a dispatched-agents ledger; ``(None, None)``
    when it is absent or unreadable. Mirrors ``coordinator_complete_entry._count_session_dispatches``
    (that module's import closure is heavy); test_receipt_and_request_import_set pins parity."""
    if not agents_file.is_file():
        return None, None
    try:
        text = agents_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    od = sum(
        1 for line in lines
        if "opus" in (line.split("\t", 1)[1] if "\t" in line else line).lower()
    )
    return text.count("\n"), od


def _agents_file(worktree_root: Path, session_id: Optional[str]) -> Optional[Path]:
    """The session's ``dispatched-agents.txt`` path; ``None`` when the session or its dir does not resolve."""
    if not session_id:
        return None
    from coordinator_core.session import core as session_core

    base = session_core.sessions_dir(str(worktree_root))
    return Path(base) / session_id / "dispatched-agents.txt" if base else None


_XL_TSHIRTS = ("XL", "XXL")
_TIER_WORDS = ("opus", "sonnet", "haiku")


def _leg_split(agents_file: Optional[Path]) -> Optional[list]:
    """``[{agent_type, tier, count}]`` over a dispatched-agents ledger, sorted by type then tier.

    A line is ``<agent_id>\\t<model>\\t<subagent_type>\\t<epoch>``; ``tier`` is the model column
    reduced to opus/sonnet/haiku when it names one, else the column as written (``unknown``
    until the row is enriched). Lines under three columns are not legs. ``None`` when the ledger
    is absent or unreadable; ``[]`` when it holds no leg.
    """
    if agents_file is None or not agents_file.is_file():
        return None
    try:
        text = agents_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    counts: dict = {}
    for line in text.split("\n"):
        cols = line.split("\t")
        if len(cols) < 3 or not cols[2].strip():
            continue
        model = cols[1].strip().lower()
        tier = next((w for w in _TIER_WORDS if w in model), model or "unknown")
        key = (cols[2].strip(), tier)
        counts[key] = counts.get(key, 0) + 1
    return [{"agent_type": a, "tier": t, "count": n} for (a, t), n in sorted(counts.items())]


def _actual_loe(worktree_root: Path, session_id: Optional[str]) -> Optional[str]:
    """T-shirt from the session's dispatch ledger; ``None`` when it does not resolve."""
    agents_file = _agents_file(worktree_root, session_id)
    if agents_file is None:
        return None
    from coordinator_core.loe_thresholds import compute_tshirt_nullable

    ad, od = _count_session_dispatches(agents_file)
    tshirt = compute_tshirt_nullable(ad, od, None)
    return tshirt if tshirt in TSHIRTS else None


def _started_at(worktree_root: Path, script_path: str) -> Optional[str]:
    rel = script_path + ".emitted.json"
    text = read_rel(worktree_root, rel)
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return _iso(doc.get("emitted_at")) if isinstance(doc, dict) else None


def _handoff_claims(worktree_root: Path, session_id: Optional[str]) -> list[str]:
    """Repo-relative baton paths of every handoff-class claim this session holds."""
    if not session_id:
        return []
    from coordinator_core.session.claims import list_claims_by_session_checked

    matches, _errors = list_claims_by_session_checked(
        session_id, str(worktree_root), classes=(_HANDOFF_CLASS,)
    )
    return [
        Path(
            os.path.relpath(
                record_homes.record_path(str(worktree_root), "handoffs", name),
                str(worktree_root),
            )
        ).as_posix()
        for class_, name in matches
        if class_ == _HANDOFF_CLASS
    ]


def _plan_rows_landed(
    worktree_root: Path, plan_rel: Optional[str], landed: set
) -> bool:
    """Every spine row of the plan is closed (not ``open``) or in ``landed``."""
    text = read_rel(worktree_root, plan_rel) if plan_rel else None
    if text is None:
        return False
    located = locate_fenced_block(text.replace("\r\n", "\n"))
    if located.status != LocateStatus.LOCATED:
        return False
    try:
        rows = yaml.safe_load(located.body) or []
    except yaml.YAMLError:
        return False
    if not isinstance(rows, list):
        return False
    return all(
        str(r.get("id")) in landed or _row_disposition(r) != "open"
        for r in rows
        if isinstance(r, dict) and r.get("id")
    )


def _observed(record: Optional[dict]) -> str:
    if not isinstance(record, dict):
        return "no review record reached the terminal commit"
    prep, build_test = record.get("prep"), record.get("tests")
    if isinstance(prep, dict) and isinstance(build_test, dict):
        refusal = mint_refusal(record, prep, build_test)
        if refusal is not None:
            return refusal
    criterion = record.get("criterion")
    if isinstance(criterion, dict):
        observation = _str(criterion.get("observation"))
        status = _str(criterion.get("status")) or "unrecorded"
        return f"criterion {status}: {observation}" if observation else f"criterion {status}"
    return "criterion not recorded"


def _prose(done_ids: list, incomplete_ids: list, record: Optional[dict], owed_after_publish: tuple = ()) -> str:
    concluded = ", ".join(done_ids) if done_ids else "none"
    remains = ", ".join(incomplete_ids) if incomplete_ids else "none"
    owed = ""
    if owed_after_publish:
        named = ", ".join(f"{o.get('row')} (register row {o.get('id')})" for o in owed_after_publish)
        owed = f"\n## Owed after publish\n\n{named}\n"
    return (
        f"## Concluded\n\n{concluded}\n\n"
        f"## Observed\n\n{_observed(record)}\n\n"
        f"## Remains\n\n{remains}\n{owed}"
    )


def _baton_id(baton_rel: str, fm: dict) -> str:
    return _str(fm.get("handoff_id")) or Path(baton_rel).stem


def _compose(
    worktree_root: Path,
    *,
    slug_source: str,
    baton_id: Optional[str],
    deliverable_id: Optional[str],
    workstream_id: Optional[str],
    plan_path: Optional[str],
    run_kind: str,
    run_id: str,
    verdict_pair: tuple,
    started_at: Optional[str],
    loe: dict,
    branch: Optional[str],
    base_sha: Optional[str],
    now: str,
    prose: str,
    local: bool = False,
) -> tuple[dict, str]:
    receipt_id = mint_receipt_id(slug_source)
    verdict, judge = verdict_pair
    fm = {
        "schema": "completion-receipt",
        "receipt_id": receipt_id,
        "baton_id": baton_id,
        "deliverable_id": deliverable_id,
        "workstream_id": workstream_id,
        "repo": _repo_key(worktree_root),
        "plan_path": plan_path,
        "branch": branch,
        "run": {"kind": run_kind, "id": run_id},
        "verdict": verdict,
        "judge": judge,
        "commit_range": {"base": base_sha, "head": None},
        "started_at": started_at,
        "concluded_at": now,
        "loe": loe,
        "prose_ref": receipt_rel_path(receipt_id, now, local=local),
        "supersedes": None,
        "approved_by": None,
        "provenance": {
            "observed_at": now,
            "derivation": _DERIVATION,
            "ref": {"branch": branch, "sha": base_sha},
        },
    }
    return fm, prose


def build_run_receipts(
    worktree_root: Path,
    request: Any,
    *,
    done_ids: list,
    incomplete_ids: list,
    record: Optional[dict],
    script_path: str,
    session_id: Optional[str],
    base_sha: Optional[str],
    branch: Optional[str],
    now: str,
    local: bool = False,
    owed_after_publish: tuple = (),
) -> list[tuple[dict, str]]:
    """One ``(frontmatter, prose)`` receipt per baton the run claimed; ``local`` homes each under
    ``.coordinator-local/`` (a warp ask run, whose product commit names it by trailer).
    ``owed_after_publish`` (``[{id, row, command}]``) is named in the prose under ``## Owed after publish``.

    Plan and warp runs record ``run.kind: execute-plan``; a run whose marker names a
    minted mise spine records ``mise-en-place`` (plan § D3). ``[]`` when no baton or
    deliverable identifies the run.
    """
    worktree_root = Path(worktree_root)
    plan_rel = request.plan_path
    plan_fm = _fm(worktree_root, plan_rel)
    run_id = Path(script_path).stem
    started_at = _started_at(worktree_root, script_path)
    actual = _actual_loe(worktree_root, session_id)
    prose = _prose(list(done_ids), list(incomplete_ids), record, tuple(owed_after_publish))
    common = dict(
        run_id=run_id, started_at=started_at, branch=branch, base_sha=base_sha, now=now,
        prose=prose, local=local,
    )

    def loe_for(sizing_rel: Optional[str]) -> dict:
        estimated = _estimate(worktree_root, sizing_rel)
        loe = {"estimated": estimated, "actual": actual}
        if estimated in _XL_TSHIRTS:
            legs = _leg_split(_agents_file(worktree_root, session_id))
            if legs is not None:
                loe["legs"] = legs
        return loe

    claims = _handoff_claims(worktree_root, session_id)

    if plan_fm.get("derived_from") == MINTED_SPINE_ORIGIN:
        return _build_inventory(
            worktree_root, request, claims, done_ids, incomplete_ids, record, loe_for, common
        )

    deliverable = request.deliverable_id or valid_deliverable_id(plan_fm.get("deliverable_id"))
    sizing_rel = _str(plan_fm.get("sizing_object"))
    landed = (
        source_rows_by_plan(worktree_root, plan_rel, list(done_ids)).get(plan_rel, set())
        if plan_rel
        else set()
    )
    all_landed = not incomplete_ids and _plan_rows_landed(worktree_root, plan_rel, landed)
    verdict_pair = judge_verdict(record, all_rows_landed=all_landed, now=now)

    batons = []
    for baton_rel in claims:
        fm = _fm(worktree_root, baton_rel)
        if deliverable and fm.get("deliverable_id") == deliverable:
            batons.append((baton_rel, fm))
    if not batons:
        sized_baton = _str(_fm_sizing(worktree_root, sizing_rel).get("baton"))
        if sized_baton and read_rel(worktree_root, sized_baton) is not None:
            batons.append((sized_baton, _fm(worktree_root, sized_baton)))
    if not batons and not deliverable:
        return []
    if not batons:
        batons.append((None, {}))

    out = []
    for baton_rel, fm in batons:
        slug = Path(baton_rel).stem if baton_rel else (Path(plan_rel).stem if plan_rel else run_id)
        out.append(
            _compose(
                worktree_root,
                slug_source=slug,
                baton_id=_baton_id(baton_rel, fm) if baton_rel else None,
                deliverable_id=deliverable or _str(fm.get("deliverable_id")),
                workstream_id=_str(fm.get("workstream")) or _str(plan_fm.get("workstream")),
                plan_path=plan_rel,
                run_kind="execute-plan",
                verdict_pair=verdict_pair,
                loe=loe_for(sizing_rel),
                **common,
            )
        )
    return out


def _fm_sizing(worktree_root: Path, sizing_rel: Optional[str]) -> dict:
    text = read_rel(worktree_root, sizing_rel) if sizing_rel else None
    if text is None:
        return {}
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _build_inventory(
    worktree_root: Path,
    request: Any,
    claims: list,
    done_ids: list,
    incomplete_ids: list,
    record: Optional[dict],
    loe_for,
    common: dict,
) -> list[tuple[dict, str]]:
    plan_rel = request.plan_path
    inventory_rel = (
        plan_rel[: -len(SPINE_SUFFIX)] + ".md" if plan_rel.endswith(SPINE_SUFFIX) else None
    )
    batons = list(claims)
    source = _str(_fm(worktree_root, inventory_rel).get("source_baton")) if inventory_rel else None
    if source:
        source_rel = _resolve_source_baton(worktree_root, inventory_rel, source)
        if source_rel and source_rel not in batons:
            batons.append(source_rel)

    planned = source_rows_by_plan(
        worktree_root, plan_rel, list(done_ids) + list(incomplete_ids)
    )
    landed = source_rows_by_plan(worktree_root, plan_rel, list(done_ids))
    plans_by_deliverable: dict = {}
    for source_plan in planned:
        text = read_rel(worktree_root, source_plan)
        did = plan_deliverable_id(text) if text is not None else None
        if did:
            plans_by_deliverable.setdefault(did, []).append(source_plan)

    out = []
    for baton_rel in batons:
        fm = _fm(worktree_root, baton_rel)
        deliverable = valid_deliverable_id(fm.get("deliverable_id"))
        joined = plans_by_deliverable.get(deliverable, []) if deliverable else []
        baton_landed = bool(joined) and all(
            planned[p] <= landed.get(p, set()) for p in joined
        )
        verdict_pair = judge_verdict(record, all_rows_landed=baton_landed, now=common["now"])
        sizing_rel = _str(fm.get("sizing_object")) or (
            _str(_fm(worktree_root, joined[0]).get("sizing_object")) if joined else None
        )
        out.append(
            _compose(
                worktree_root,
                slug_source=Path(baton_rel).stem,
                baton_id=_baton_id(baton_rel, fm),
                deliverable_id=deliverable,
                workstream_id=_str(fm.get("workstream")),
                plan_path=joined[0] if joined else None,
                run_kind="mise-en-place",
                verdict_pair=verdict_pair,
                loe=loe_for(sizing_rel),
                **common,
            )
        )
    return out


def _resolve_source_baton(
    worktree_root: Path, inventory_rel: str, source: str
) -> Optional[str]:
    """The ``source_baton`` path (relative to the inventory record) as a repo-relative path."""
    candidate = (worktree_root / inventory_rel).parent / source
    try:
        rel = Path(os.path.normpath(candidate)).resolve().relative_to(worktree_root.resolve())
    except ValueError:
        return None
    rel_posix = rel.as_posix()
    return rel_posix if read_rel(worktree_root, rel_posix) is not None else None


def write_run_receipts(worktree_root: Path, built: list[tuple[dict, str]]) -> list[str]:
    """Write every built receipt; on the first failure delete those already written and re-raise.

    Returns the repo-relative paths written, in input order.
    """
    worktree_root = Path(worktree_root)
    written: list[str] = []
    try:
        for fm, prose in built:
            written.append(write_receipt(worktree_root, fm, prose))
    except Exception:
        _remove(worktree_root, written)
        raise
    return written


def _remove(worktree_root: Path, rels: list[str]) -> None:
    for rel in rels:
        try:
            (worktree_root / rel).unlink()
        except OSError:
            pass
