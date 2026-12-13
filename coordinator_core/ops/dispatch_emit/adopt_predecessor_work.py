"""``dispatch.adopt_predecessor_work``: a fresh-chain refire adopts the kept uncommitted work of a halted run.

Params: ``run_id`` (the fresh run), ``predecessor`` (a halted or superseded run of the same sizing). Each path
the predecessor's ``kept.json`` records, and each ``evicted.json`` path whose live blob equals its recorded own
blob, is credited into the fresh run's ``manifest.json`` ``write_baseline``
(set to HEAD's blob, or null when HEAD lacks it, so the live bytes read as the run's own write) only while the
live blob carries a recorded print (``write_baseline._carries_print``); a path a foreign rewrite dropped, or that
is absent, is refused and named. ``run.json`` then records ``adopted_from``; both writes are ``locked_rmw``.
A manifest-declared path no receipt covers is credited from the predecessor's ``manifest.json`` scope by a weaker
rule: no print check, only that its live blob moved off the recorded baseline (or equals a ``blobs`` pin), so a
foreign rewrite of such a path is adopted; ``run.json`` ``adopted_provenance`` and the reply's ``provenance`` name
each path's source. A ``blobs`` pin for a path outside that scope is ignored and not named.
``only_pinned: true`` (requires ``blobs``) credits only explicit pins matching live blobs. A present manifest
supplies the write scope. With no manifest, the pin must also match the predecessor's ``evicted.json`` blob.
Pins outside scope, absent, or mismatched are refused and named.
A predecessor must bind the same sizing and have a halt record. Landed or resumed predecessors and the run
itself are refused. For manifestless pins, an explicit run stage must be halted.
A repeat adoption of the same predecessor replies ``applied: false``.
Adoption is explicit: ``resumed_from`` semantics are untouched. In-process, zero git spawns.
Reply: ``{ok, run_id, predecessor, applied, adopted: [path], refused: {path: reason}[, provenance: {path: source}]}`` (``provenance`` only when something was adopted) or ``{ok: false, error}``.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.rebind_contract import (
    ADOPTED,
    APPLIED,
    OP_ADOPT_PREDECESSOR_WORK,
    REFUSED,
)

OP_NAME = OP_ADOPT_PREDECESSOR_WORK

#: run.json key listing the predecessor runs whose kept work the run adopted.
ADOPTED_FROM_FIELD = "adopted_from"

#: run.json key mapping each adopted predecessor to ``{path: the record the credit came from}``.
PROVENANCE_FIELD = "adopted_provenance"

#: reply key mapping each adopted path to the record its credit came from.
PROVENANCE_REPLY = "provenance"

_ADOPTABLE = ("halted", "superseded")


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _norm_sizing(value: object) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    return PurePosixPath(value.replace("\\", "/")).as_posix()


def _sizing_of(home: Path) -> Optional[str]:
    """The sizing a run record binds: ``run.json`` ``sizing_rel``, else ``halted.json``'s."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object

    for name in ("run.json", "halted.json"):
        found = _norm_sizing((_read_json_object(home / name) or {}).get("sizing_rel"))
        if found:
            return found
    return None


def _predecessor_refusal(
    root: Path, run_id: str, predecessor: str, home: Path, *, manifestless_pins: bool
) -> Optional[str]:
    """Why ``predecessor`` is not adoptable, else None."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    marker = ask_contract._read_json_object(home / "halted.json")
    if marker is None:
        stage = (ask_contract.read_run_stage(root, predecessor) or {}).get("stage")
        if stage == "landed":
            return f"{predecessor} landed; it is not a halted or superseded run"
        return f"{predecessor} has no halt record: it is still running and its kept set is not final"
    status = marker.get("status")
    if status not in _ADOPTABLE:
        return f"{predecessor} is {status!r}; only a halted or superseded run is adoptable"
    if manifestless_pins:
        stage = (ask_contract.read_run_stage(root, predecessor) or {}).get("stage")
        if stage is not None and stage != "halted":
            return f"{predecessor} is in stage {stage!r}; evicted pins require a terminal predecessor"
    fresh = _sizing_of(ask_contract.record_dir(root, run_id))
    theirs = _sizing_of(home)
    if fresh is None or theirs is None:
        return f"cannot compare sizings: {run_id if fresh is None else predecessor} binds none"
    if fresh != theirs:
        return f"{predecessor} is a run of {theirs}, not {fresh}"
    return None


def _credit(root: Path, kept: dict, evicted: Optional[dict] = None) -> tuple[dict, dict]:
    """``(credited {path: baseline value}, refused {path: reason})`` over the predecessor's kept prints and its
    ``evicted`` own blobs (``{path: blob sha}``; credited only while the live blob equals the recorded one)."""
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
    from coordinator_core.ops.dispatch_emit.write_baseline import _carries_print

    held: list[str] = []
    refused: dict[str, str] = {}
    evicted = evicted or {}
    for rel in sorted({*kept, *evicted}):
        live = fingerprint(root, rel)
        prints = kept.get(rel, frozenset())
        if live is None:
            refused[rel] = "absent from the worktree"
        elif live == evicted.get(rel) or live in prints or any(_carries_print(root, rel, p, live) for p in sorted(prints)):
            held.append(rel)
        else:
            refused[rel] = "live blob carries no recorded print (rewritten by foreign work)"
    head = head_blobs(root, held) if held else {}
    return {rel: (head[rel][1] if rel in head else None) for rel in held}, refused


def _credit_manifest(
    root: Path, pred_home: Path, skip: set, pinned: dict
) -> tuple[dict, dict, dict]:
    """``(credited, refused, source)`` over the predecessor manifest's write scope not covered by a kept/evicted receipt.

    A path is credited only when its live blob differs from the predecessor's recorded baseline (HEAD's blob when
    the baseline names none), or equals a caller-pinned blob (``pinned`` {path: sha}); an unreadable manifest, an
    absent path, or a live blob still at the baseline is refused and named."""
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.kept_work import _norm, fingerprint, manifest_paths

    if not (pred_home / "manifest.json").is_file():
        return {}, {}, {}
    try:
        scope = manifest_paths([pred_home])
        doc = json.loads((pred_home / "manifest.json").read_text(encoding="utf-8"))
    except Exception:
        scope, doc = None, None
    if scope is None or not isinstance(doc, dict):
        return {}, {"manifest.json": "predecessor manifest is unreadable; nothing credited from it"}, {}
    base = doc.get("write_baseline") if isinstance(doc.get("write_baseline"), dict) else {}
    base = {_norm(p): v for p, v in base.items()}
    todo = sorted(scope - skip)
    head = head_blobs(root, todo) if todo else {}
    held: list[str] = []
    refused: dict[str, str] = {}
    source: dict[str, str] = {}
    for rel in todo:
        live = fingerprint(root, rel)
        if live is None:
            refused[rel] = "absent from the worktree"
            continue
        if rel in pinned and live == pinned[rel]:
            held.append(rel)
            source[rel] = "pinned blob hash within the predecessor manifest scope"
            continue
        was = base[rel] if rel in base else (head[rel][1] if rel in head else None)
        if live == was:
            refused[rel] = "live blob is still the predecessor's baseline (no predecessor write to adopt)"
        else:
            held.append(rel)
            source[rel] = "predecessor halted/manifest record"
    return {rel: (head[rel][1] if rel in head else None) for rel in held}, refused, source


def _credit_pinned(
    root: Path, pred_home: Path, pinned: dict, evicted: Optional[dict] = None
) -> tuple[dict, dict, dict]:
    """Credit matching live pins in manifest scope or against exact evicted blobs when supplied."""
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint, manifest_paths

    if evicted is None:
        try:
            scope = manifest_paths([pred_home])
        except Exception:
            scope = None
        if scope is None:
            return {}, {rel: "predecessor manifest is unreadable; pin not credited" for rel in sorted(pinned)}, {}
        outside = "pinned path is outside the predecessor manifest scope"
        provenance = "pinned blob hash within the predecessor manifest scope"
    else:
        scope = evicted
        outside = f"pinned path is missing from predecessor {EVICTED_FILE}"
        provenance = EVICTED_FILE
    held: list[str] = []
    refused: dict[str, str] = {}
    for rel, pin in sorted(pinned.items()):
        if rel not in scope:
            refused[rel] = outside
            continue
        if evicted is not None and evicted[rel] != pin:
            refused[rel] = "pinned blob differs from the recorded evicted blob"
            continue
        live = fingerprint(root, rel)
        if live is None:
            refused[rel] = "absent from the worktree"
        elif live != pin:
            refused[rel] = "live blob differs from the pinned blob"
        else:
            held.append(rel)
    head = head_blobs(root, held) if held else {}
    source = dict.fromkeys(held, provenance)
    return {rel: (head[rel][1] if rel in head else None) for rel in held}, refused, source


def _merge_baseline(root: Path, manifest: Path, credited: dict) -> None:
    """Set each credited path's ``write_baseline`` entry under one manifest RMW, in canonical form."""
    from coordinator_core.locked_write import MutateAbort, locked_rmw
    from coordinator_core.ops.dispatch_emit.reply_sidecar import canonical_json

    def mutate(old: str) -> str:
        try:
            data = json.loads(old)
        except ValueError as exc:
            raise MutateAbort(f"{manifest.name} is not JSON") from exc
        base = data.get("write_baseline") if isinstance(data, dict) else None
        if not isinstance(base, dict):
            raise MutateAbort(f"{manifest.name} carries no write_baseline to credit into")
        if all(p in base and base[p] == v for p, v in credited.items()):
            return old
        base.update(credited)
        return canonical_json(data)

    locked_rmw(manifest, mutate, repo_root=root)


def _record_adoption(root: Path, run_json: Path, predecessor: str, provenance: Optional[dict] = None) -> bool:
    """Append ``predecessor`` to run.json ``adopted_from`` under one RMW; False when already listed."""
    from coordinator_core.locked_write import MutateAbort, locked_rmw

    added = [False]

    def mutate(old: str) -> str:
        try:
            data = json.loads(old)
        except ValueError as exc:
            raise MutateAbort("run.json is not JSON") from exc
        if not isinstance(data, dict):
            raise MutateAbort("run.json is not an object")
        prior = data.get(ADOPTED_FROM_FIELD)
        prior = [p for p in prior if isinstance(p, str)] if isinstance(prior, list) else []
        if predecessor in prior:
            return old
        data[ADOPTED_FROM_FIELD] = prior + [predecessor]
        if provenance:
            recorded = data.get(PROVENANCE_FIELD)
            recorded = recorded if isinstance(recorded, dict) else {}
            data[PROVENANCE_FIELD] = {**recorded, predecessor: dict(sorted(provenance.items()))}
        added[0] = True
        return json.dumps(data, sort_keys=True) + "\n"

    locked_rmw(run_json, mutate, repo_root=root)
    return added[0]


def adopt_predecessor_work(
    root: Path, run_id: str, predecessor: str, blobs: Optional[dict] = None, only_pinned: bool = False
) -> dict:
    """Adopt ``predecessor``'s kept work into ``run_id``; the handler's body, callable without IPC.

    ``blobs`` optionally pins ``{path: blob sha}`` for inherited incumbent blobs; each is credited only for a path
    in the predecessor manifest scope whose live blob equals the pin. The reply's ``provenance`` maps each adopted
    path to its source record. ``only_pinned`` requires a non-empty pin map and credits only explicit pins.
    If the predecessor has no manifest, each pin must also match its recorded evicted blob."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort
    from coordinator_core.ops.dispatch_emit import ask_contract, halt_tree_evict
    from coordinator_core.ops.dispatch_emit.kept_work import _norm, kept_fingerprints
    from coordinator_core.ops.dispatch_emit.refire_inherited_scope import advise_unparsable
    from coordinator_core.session.declared_writes import declare_write

    if run_id == predecessor:
        return _refuse(f"{run_id} cannot adopt its own work")
    if only_pinned and not blobs:
        return _refuse("only_pinned requires a non-empty blobs pin map")
    try:
        fresh_home = ask_contract.record_dir(root, run_id)
        pred_home = ask_contract.record_dir(root, predecessor)
    except ValueError as exc:
        return _refuse(str(exc))
    run_json, manifest = fresh_home / "run.json", fresh_home / "manifest.json"
    run = ask_contract._read_json_object(run_json)
    if run is None:
        return _refuse(f"{run_id} has no run.json")
    if not manifest.is_file():
        return _refuse(f"{run_id} has no manifest.json; adopt after the stage")
    manifestless_pins = False
    if only_pinned:
        try:
            (pred_home / "manifest.json").lstat()
        except FileNotFoundError:
            manifestless_pins = True
        except OSError:
            pass  # Keep the manifest's refusal path when absence cannot be established.
    why = _predecessor_refusal(root, run_id, predecessor, pred_home, manifestless_pins=manifestless_pins)
    if why:
        return _refuse(why)
    reply = {"ok": True, "run_id": run_id, "predecessor": predecessor, APPLIED: False, ADOPTED: [], REFUSED: {}}
    prior = run.get(ADOPTED_FROM_FIELD)
    if isinstance(prior, list) and predecessor in prior:
        return reply
    advise_unparsable(pred_home)
    evicted = {p: e["blob"] for p, e in halt_tree_evict._load(pred_home).items()}
    pins = {_norm(p): v for p, v in (blobs or {}).items() if _norm(p) and isinstance(v, str)}
    if only_pinned:
        credited, refused, source = _credit_pinned(root, pred_home, pins, evicted if manifestless_pins else None)
    else:
        kept = kept_fingerprints(pred_home)
        credited, refused = _credit(root, kept, evicted)
        source = {rel: ("kept.json" if rel in kept else "evicted.json") for rel in credited}
        m_credited, m_refused, m_source = _credit_manifest(root, pred_home, {*kept, *evicted}, pins)
        credited.update(m_credited)
        refused.update(m_refused)
        source.update(m_source)
    reply[REFUSED] = refused
    if not credited:
        return reply
    try:
        from coordinator_core.ops.dispatch_emit import ask_stage_receipt

        _merge_baseline(root, manifest, credited)
        ask_stage_receipt.refresh_handle(root, fresh_home)
        reply[APPLIED] = _record_adoption(root, run_json, predecessor, source)
    except (OSError, LockTimeout, MutateAbort) as exc:
        return _refuse(f"adoption of {predecessor} not recorded: {exc}")
    declare_write(manifest)
    declare_write(run_json)
    if reply[APPLIED]:
        reply[ADOPTED] = sorted(credited)
        reply[PROVENANCE_REPLY] = dict(sorted(source.items()))
    return reply


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.adopt_predecessor_work": credit a halted or superseded predecessor's kept work to a fresh run.

    Params `{run_id, predecessor[, blobs {path: sha}][, only_pinned bool]}`; `only_pinned: true` requires matching
    live pins in manifest scope or exact evicted evidence when the manifest is absent. See the module docstring."""
    from coordinator_core.lifecycle import main_worktree_root

    if repo_root is None:
        return {"error": f"{OP_NAME} requires repo_root"}
    params = params if isinstance(params, dict) else {}
    run_id, predecessor = params.get("run_id"), params.get("predecessor")
    if not isinstance(run_id, str) or not run_id:
        return {"error": f"{OP_NAME} requires run_id"}
    if not isinstance(predecessor, str) or not predecessor:
        return {"error": f"{OP_NAME} requires predecessor"}
    blobs = params.get("blobs")
    only_pinned = params.get("only_pinned", False)
    if not isinstance(only_pinned, bool):
        return {"error": f"{OP_NAME} only_pinned must be a boolean"}
    return adopt_predecessor_work(
        main_worktree_root(Path(repo_root)),
        run_id,
        predecessor,
        blobs if isinstance(blobs, dict) else None,
        only_pinned,
    )
