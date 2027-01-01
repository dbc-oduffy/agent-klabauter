"""coordinator_core.ops.dispatch_emit.run_lineage -- which earlier runs are a run's own kin.

Purpose: the lineage readers `ask_stage` once owned, in a module with a light import closure so
`hunk_provenance` and `pre_existing_ruling` reach them without loading `ask_stage` (and through it
`emit`, `pathspec` and `inventory_mint`).

Negative-spec:
    - Imports nothing from `ask_stage`, `emit`, `pathspec` or `inventory_mint`.
"""

from __future__ import annotations

import bisect
import os
import re
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from coordinator_core.ops._path_guard import safe_id


def chain_kin(
    root: Path, run_id: str, candidates: Iterable[str], held_records: Optional[list[dict]] = None
) -> set[str]:
    """The `candidates` that are `run_id`'s own chain: a record under `run_id` plus a `-` suffix (a
    stage call with a suffixed id), runs bound to the same sizing (a chained
    run's `chained_from` ancestor and descendants carry the sizing it hands on) and any run on its
    `resumed_from` chain. Their claims are the same work, never a peer's overlap.
    A run's sizings are its bound one plus its `earlier_sizings`, so a refire rebound to a newer sizing
    still owns the runs bound to the one it replaced; an `ask-` run with no recorded sizing at all is
    kin when its trailing hex is the hex a sizing of this run carries.
    Trap: a run with no bound sizing has no kin by sizing."""
    candidates = list(candidates)
    if not candidates:
        return set()
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    # trap: `owner_of` calls this once per path of a landing; `held_records` stats every token, so an
    # unmemoized read made a few-hundred-path joint land cost minutes.
    def sizing_by_run(records) -> dict:
        return {r.get("run_id"): r.get("sizing_rel") for r in records}

    try:
        tokens = (
            sizing_by_run(held_records) if held_records is not None
            else call_io_scope.memo("chain-kin-held-tokens", str(root), lambda: sizing_by_run(run_token.held_records(root)))
        )
    except (OSError, ValueError, KeyError, TypeError):
        tokens = {}

    # trap: `run_id`'s own record can be rebound within the call; `read_run_once` keys on its (inode, mtime_ns, size).
    def sizings_of(rid: str) -> set[str]:
        try:
            rec = read_run_once(record_dir(root, rid)) or {}
        except ValueError:
            rec = None
        rec = rec or {}
        rels = [rec.get("sizing_rel") or tokens.get(rid), *(rec.get(rl.EARLIER_SIZINGS_FIELD) or ())]
        return {str(r).replace("\\", "/") for r in rels if r and isinstance(r, (str, Path))}

    mine = sizings_of(run_id)
    my_hexes = sizing_hexes(mine)
    chain: set[str] = set()
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        try:
            prev = (read_run_once(record_dir(root, cur)) or {}).get(rl.RESUMED_FROM_FIELD)
        except ValueError:
            break
        if not (isinstance(prev, str) and prev and prev not in chain and prev != run_id):
            break
        chain.add(prev)
        cur = prev
    own_prefix = run_id + "-"
    out: set[str] = set()
    for rid in candidates:
        if rid in chain or rid.startswith(own_prefix):
            out.add(rid)
            continue
        theirs = sizings_of(rid)
        if (mine & theirs) or (not theirs and rid.startswith("ask-") and rid.rsplit("-", 1)[-1] in my_hexes):
            out.add(rid)
    return out


def _stamp(run_id: str) -> str:
    return (re.findall(r"\d{8}T\d{6}", run_id) or [""])[-1]


def read_run_once(dir_: Path) -> Optional[dict]:
    """`requirements_ledger.read_run(dir_)`, read and parsed once per `call_io_scope` while run.json's
    (inode, mtime_ns, size) is unchanged. Callers never mutate the result."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    if not call_io_scope.scope_open():
        return rl.read_run(dir_)
    target = os.path.join(dir_, rl.RUN_FILE)
    try:
        st = os.stat(target)
    except OSError:
        return None
    return call_io_scope.memo("run-json", f"{target}\0{st.st_ino}\0{st.st_mtime_ns}\0{st.st_size}", lambda: rl.read_run(dir_))


def _record_root_index(base: Path) -> tuple[list, dict]:
    """(sorted entry names, `{token: names}` filled by `_named_for` as tokens are asked) from the scope's one
    scan of `base`, built once per `call_io_scope`. Raises OSError/ValueError as the scan does."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    return call_io_scope.memo("record-root-index", str(base), lambda: (stranded_sibling.root_names(base), {}))


def _named_for(index: tuple[list, dict], stems: set, tokens: set) -> list:
    """The sorted safe index names that start `warp-<stem>-` for a stem or carry a 6-character token as a dash part."""
    names, by_part = index
    found: set = set()
    for token in tokens:
        if token not in by_part:
            holding = [n for n in names if token in n] if len(token) == 6 else []
            by_part[token] = [n for n in holding if token in n.split("-")]
        found.update(by_part[token])
    for stem in stems:
        prefix = f"warp-{stem}-"
        for at in range(bisect.bisect_left(names, prefix), len(names)):
            if not names[at].startswith(prefix):
                break
            found.add(names[at])
    return sorted(n for n in found if safe_id(n))


def _halt_status(rd: Path) -> tuple[Optional[str], Optional[str]]:
    """(status, halted kind) of a record dir's `halted.json`; (None, None) when absent or unreadable."""
    import json

    try:
        doc = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(doc, dict):
        return None, None
    return doc.get("status"), doc.get("halted")


def original_run_id(root: Path, run_id: str) -> str:
    """The head of `run_id`'s `resumed_from` chain (itself when it resumed nothing)."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    seen = {run_id}
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        try:
            prev = (rl.read_run(record_dir(root, cur)) or {}).get(rl.RESUMED_FROM_FIELD)
        except ValueError:
            break
        if not (isinstance(prev, str) and prev and prev not in seen):
            break
        seen.add(prev)
        cur = prev
    return cur


def abandoned_successor_original(root: Path, sizing_rel: str) -> Optional[tuple[str, tuple[str, ...]]]:
    """(original run id, abandoned successors) for a sizing refire: the oldest run bound to `sizing_rel` that is still resumable (halted, never abandoned) when newer runs of the same sizing were abandoned, else None. A refire resumes the original; the abandoned successors are what the submit reply discloses. Never raises."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    want = str(sizing_rel).replace("\\", "/")
    stem = PurePosixPath(want).stem
    tokens = {stem, *sizing_hexes([want])}
    try:
        # trap: reading every run dir's records costs seconds at ~9k runs and starves the submit hook's budget;
        # a run bound to this sizing is named for its stem or its 6-hex token, the filter run_lineage_ids uses.
        from coordinator_core.ops.dispatch_emit import halted_run as hr

        earlier = hr.earlier_runs(Path(root), want, tokens)
        if earlier is None:
            names = sorted(
                p.name
                for p in (Path(root) / RECORD_DIR_ROOT).iterdir()
                if safe_id(p.name) and any(t in p.name for t in tokens) and p.is_dir()
            )
        else:
            names = sorted(
                n for n in {*hr.bound_runs(Path(root), want), *earlier}
                if safe_id(n) and any(t in n for t in tokens) and (Path(root) / RECORD_DIR_ROOT / n).is_dir()
            )
        resumable: list[str] = []
        abandoned: list[str] = []
        for name in names:
            rd = Path(root) / RECORD_DIR_ROOT / name
            rec = rl.read_run(rd) or {}
            status, kind = _halt_status(rd)
            bound = {str(r).replace("\\", "/") for r in (rec.get("sizing_rel"), *(rec.get(rl.EARLIER_SIZINGS_FIELD) or ())) if r}
            if not bound:
                try:
                    import json

                    bound = {str(json.loads((rd / "halted.json").read_text(encoding="utf-8")).get("sizing_rel") or "").replace("\\", "/")}
                except (OSError, ValueError, AttributeError):
                    bound = set()
            if want not in bound or not _stamp(name):
                continue
            if kind == "abandoned":
                abandoned.append(name)
            elif status == "halted":
                resumable.append(name)
        if not resumable or not abandoned:
            return None
        original = min(resumable, key=_stamp)
        successors = tuple(a for a in abandoned if _stamp(a) > _stamp(original))
        return (original, successors) if successors else None
    except (OSError, ValueError, TypeError):
        return None


def carry_over(root: Path, predecessor: str, successor: str) -> dict:
    """Re-apply the predecessor's ledger (notes, register rows, `credit.jsonl` credit_chunks, `order.jsonl` order_rows) onto `successor` when it lacks them; `{predecessor, successor, carried, reason, copied}`. `carried` is False with a `reason` when nothing could be applied; never raises."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit import run_accept_partial
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.run_credit import CREDIT_FILE
    from coordinator_core.ops.dispatch_emit.run_order import ORDER_FILE

    out: dict = {"predecessor": predecessor, "successor": successor, "carried": False, "reason": "", "copied": []}
    if predecessor == successor or not (safe_id(predecessor) and safe_id(successor)):
        out["reason"] = "predecessor and successor are not two distinct run ids"
        return out
    pd, sd = record_dir(root, predecessor), record_dir(root, successor)
    if not pd.is_dir():
        out["reason"] = f"predecessor {predecessor} has no run record dir, so there is no ledger to re-apply"
        return out
    if not sd.is_dir():
        out["reason"] = f"successor {successor} has no run record dir yet"
        return out
    copied: list[str] = []
    try:
        copied.extend(rl.carry_register(root, predecessor, successor))
        copied.extend(str(e["id"]) for e in rl.carry_notes(root, [predecessor], successor))
        copied.extend(f"accept_partial:{c}" for c in run_accept_partial.carry(root, predecessor, successor))
    except (OSError, ValueError, rl.LedgerRefused) as exc:
        out["reason"] = f"register carry refused: {exc}"
    for fname in (CREDIT_FILE, ORDER_FILE):
        src, dst = pd / fname, sd / fname
        try:
            if src.is_file() and not dst.is_file():
                dst.write_bytes(src.read_bytes())
                copied.append(fname)
        except OSError as exc:
            out["reason"] = out["reason"] or f"{fname} not copied: {exc}"
    out["copied"] = copied
    if copied:
        out["carried"], out["reason"] = True, ""
    elif not out["reason"]:
        out["reason"] = f"predecessor {predecessor} held no notes, register rows, credit_chunks or order_rows to re-apply"
    return out


def sizing_hexes(sizing_rels: Iterable[str]) -> set[str]:
    """The trailing 6-hex token of each sizing's stem: the hex an `ask-<stamp>-<hex>` run minted with it carries."""
    out: set[str] = set()
    for rel in sizing_rels:
        tail = PurePosixPath(rel).stem.rsplit("-", 1)[-1]
        if re.fullmatch(r"[0-9a-f]{6}", tail):
            out.add(tail)
    return out


def _recorded_sizings(rec: dict) -> set[str]:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    rels = (rec.get("sizing_rel"), *(rec.get(rl.EARLIER_SIZINGS_FIELD) or ()))
    return {str(r).replace("\\", "/") for r in rels if r and isinstance(r, (str, Path))}


def run_lineage_ids(root: Path, run_id: str) -> frozenset:
    """`run_id` plus every run it shares a `resumed_from` lineage with: its recorded ancestors (staged warp id -> ask id)
    and its descendants (ask id -> the warp run expanded from it), `CARRIED_HOP_CAP` hops each way. A descendant is a
    record dir named for this lineage's sizing stem or 6-hex token whose run.json `resumed_from` is a member or whose
    sizing is a member's; never a read of every run dir. An unsafe id or an unreadable record adds nothing; never raises."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    def record(rid: str) -> dict:
        try:
            return read_run_once(record_dir(Path(root), rid)) or {}
        except (OSError, ValueError):
            return {}

    def compute() -> frozenset:
        members = [run_id]
        cur = run_id
        for _ in range(rl.CARRIED_HOP_CAP):
            prev = record(cur).get(rl.RESUMED_FROM_FIELD)
            if not isinstance(prev, str) or not prev or prev in members:
                break
            members.append(prev)
            cur = prev
        try:
            index = _record_root_index(record_dir(Path(root), run_id).parent)
        except (OSError, ValueError):
            return frozenset(members)
        sizings = set().union(*(_recorded_sizings(record(m)) for m in members))
        stems = {PurePosixPath(s).stem for s in sizings}
        tokens = sizing_hexes(sizings) | {
            t for m in members for t in m.split("-") if re.fullmatch(r"[0-9a-f]{6}", t)
        }
        later = min((_stamp(m) for m in members if _stamp(m)), default="")
        pending = [
            n for n in _named_for(index, stems, tokens)
            if n not in members and (not _stamp(n) or _stamp(n) > later)
        ]
        for _ in range(rl.CARRIED_HOP_CAP):
            grew = [
                n for n in pending
                if record(n).get(rl.RESUMED_FROM_FIELD) in members or (_recorded_sizings(record(n)) & sizings)
            ]
            if not grew:
                break
            members.extend(grew)
            pending = [n for n in pending if n not in grew]
        return frozenset(members)

    try:
        return call_io_scope.memo("run-lineage-ids", f"{root}\0{run_id}", compute)
    except (OSError, ValueError, TypeError):
        return frozenset({run_id})


def lineage_kin(root: Path, run_id: str) -> tuple[str, ...]:
    """The earlier runs `chain_kin` reads as `run_id`'s own, discovered from one listing of the record
    homes: the `resumed_from` chain plus each record dir whose stamp precedes `run_id`'s and whose name
    is `warp-<sizing stem>-...` or `ask-<stamp>-<sizing hex>`. Never raises; unreadable lineage is empty."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    try:
        rec = rl.read_run(record_dir(root, run_id)) or {}
        rels = {str(r).replace("\\", "/") for r in (rec.get("sizing_rel"), *(rec.get(rl.EARLIER_SIZINGS_FIELD) or ())) if r}
        stems = {PurePosixPath(r).stem for r in rels}
        hexes = sizing_hexes(rels)
        mine = (re.findall(r"\d{8}T\d{6}", run_id) or [""])[-1]
        names = [p.name for p in record_dir(root, run_id).parent.iterdir()] if (stems and mine) else []
        found: list[str] = list(_resumed_chain(root, run_id))
        for name in sorted(names):
            stamp = (re.findall(r"\d{8}T\d{6}", name) or [""])[-1]
            if name == run_id or not safe_id(name) or not stamp or stamp >= mine:
                continue
            if any(name.startswith(f"warp-{s}-") for s in stems) or (
                name.startswith("ask-") and name.rsplit("-", 1)[-1] in hexes
            ):
                found.append(name)
        return tuple(sorted(chain_kin(root, run_id, found)))
    except (OSError, ValueError, TypeError):
        return ()
