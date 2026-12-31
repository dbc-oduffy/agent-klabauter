"""Which paths of a landing carry a record that the run wrote them, and how the EM accepts one that does not.

The one judge of ``dispatch.land_run``, ``dispatch.terminal_commit`` and ``dispatch.land_verified_remainder``.
Proof of a file is a journaled edit, an adopted or withheld own blob whose own-delta image can be derived, the
image of a source-only result (its rows' work-entry to finished delta on HEAD), or an EM record or a ``dispatch.claim_cli_write`` claim of exactly its bytes on which no peer has a claim (a claim only
for a file its stage found as HEAD has it). A write print is not proof, nor is an evicted blob: both can be a
raw image of the shared file. Proof of a deletion is ``hand_edit_record.deleted_paths``. No process spawn.
"""

from __future__ import annotations

import difflib
import json
from collections import Counter
from pathlib import Path
from typing import Callable, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from coordinator_core.ops._path_guard import safe_id

NO_RECORD_OF_A_WRITE = "no-record-of-a-run-write"
#: the ``accept_blobs`` value that accepts a file's absence.
DELETED = "deleted"
#: listed lines per path; past it the text names the command that shows the rest.
LISTED_LINES_MAX = 200
_PROVEN_SOURCES = ("journal", "withheld", "adopted")


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _landing_bytes(root: Path, path: str, landing: Mapping[str, bytes]) -> Optional[bytes]:
    if path in landing:
        return landing[path]
    try:
        return (root / path).read_bytes()
    except OSError:
        return None


def claimants(root: Path, run_id: str, path: str, tip: bytes, data: bytes) -> Tuple[str, ...]:
    """The peer runs that claim a line of `data` or a deletion in it, or whose claims cannot be read."""
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    found = peer_claims(root, run_id, path, _lf(tip), _lf(data))
    return tuple(sorted({*(s[2] for s in found.spans), *found.deleted, *found.unreadable}))


def peer_only_remainders(root: Path, run_id: Optional[str], paths: Collection[str]) -> frozenset:
    """The ``paths`` of which HEAD holds the run's whole own image and the worktree changes only peer runs' recorded
    lines. A path with any doubt is left out: a line nobody recorded may be the run's own unlanded work."""
    wanted = sorted(set(paths))
    if not run_id or not wanted:
        return frozenset()
    try:
        return _peer_only_remainders(Path(root), run_id, wanted)
    except Exception:  # noqa: BLE001 -- an unreadable record proves nothing: every path stays unlanded
        return frozenset()


def _peer_only_remainders(root: Path, run_id: str, wanted: list) -> frozenset:
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit.own_delta_live import derive_own_delta
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    head, own, cache, out = HeadView(root, wanted), derive_own_delta(root, run_id, wanted), {}, set()
    for path in wanted:
        tip, mine = head.head_bytes(path) if head.entry(path) is not None else None, own.get(path)
        if tip is None or mine is None or mine.image is None or _lf(mine.image) != _lf(tip):
            continue
        tip, tree = _lf(tip), _lf((root / path).read_bytes())
        claims = peer_claims(root, run_id, path, tip, tree, cache=cache)
        if claims.unreadable or claims.deleted:
            continue
        changes = [
            code for code in difflib.SequenceMatcher(
                None, tip.splitlines(), tree.splitlines(), autojunk=False).get_opcodes() if code[0] != "equal"
        ]
        if all(
            tag == "insert" and all(any(s[0] <= n < s[1] for s in claims.spans) for n in range(j1, j2))
            for tag, _i1, _i2, j1, j2 in changes
        ):
            out.add(path)
    return frozenset(out)


def _beyond(tip: bytes, image: bytes, staged: bytes) -> bool:
    """Whether `staged` adds a line to `tip`, or drops one of its lines, that `image` does not."""
    def change(new: bytes) -> tuple:
        old, lines = _lf(tip).splitlines(), _lf(new).splitlines()
        dropped: set = set()
        for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, old, lines, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                dropped.update(range(i1, i2))
        return dropped, Counter(lines) - Counter(old)

    if _lf(staged) == _lf(image):
        return False
    (own_dropped, own_added), (dropped, added) = change(image), change(staged)
    return bool(dropped - own_dropped or added - own_added)


def _work_entry_images(root: Path, run_id: str, paths: Collection[str]) -> Dict[str, bytes]:
    """``{path: own image}`` of the ``paths`` the run's source-only result holds. An unreadable result proves nothing."""
    from coordinator_core.ops.dispatch_emit import source_only_contract
    from coordinator_core.ops.dispatch_emit.own_delta_live import derive_own_delta

    try:
        result = source_only_contract.read_result(root, run_id)
    except source_only_contract.SourceOnlyUnreadable:
        return {}
    held = [p for p in paths if p in (result or {}).get("paths", ())]
    deltas = derive_own_delta(root, run_id, held) if held else {}
    return {p: d.image for p, d in deltas.items() if d.image is not None}


def unproven(
    root: Path, run_id: Optional[str], paths: Sequence[str], union=None, *, whole: bool = False,
    landing: Optional[Mapping[str, bytes]] = None, own_bytes: Optional[Callable[[Sequence[str]], list]] = None,
    session_id: Optional[str] = None, created_in_folder: Optional[list] = None,
    by_claim: Optional[set] = None,
) -> set:
    """The ``paths`` whose landing bytes (``landing``, else the worktree file; absent: a deletion) no record shows the
    run wrote. ``whole`` marks a route that commits those bytes as they are, so they must equal the run's own-delta
    image; otherwise the caller stages the run's hunks, and bytes given in ``landing`` may change nothing the image
    does not. A file HEAD lacks is also proven, while no other run or session
    holds it, by the session's last recorded write (``own_bytes``), by the bytes the run's chain kept, or by its creation
    since the stage in a declared folder; ``created_in_folder`` (out-param) receives the last kind,
    ``by_claim`` (out-param) the paths a ``dispatch.claim_cli_write`` claim proves.

    trap: a run with no record dir is not judged: it has no journal, and an acceptance would have no home."""
    if not run_id or not safe_id(run_id):
        return set()
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import cli_write_claim, hand_edit_record, hunk_provenance, own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    root, home, given = Path(root), record_dir(root, run_id), landing or {}
    judged = [p for p in dict.fromkeys(paths) if not hunk_provenance._is_registry_surface(p)]
    if not judged or not home.is_dir():
        return set()
    if union is None:
        from coordinator_core.ops.dispatch_emit.refire_own_delta_union import own_delta_union

        union = own_delta_union(root, run_id)
    head = HeadView(root, judged)
    homes = hand_edit_record.chain_homes(root, run_id)
    journaled = own_edit_journal.entries(home)
    out: set = set()
    left: Dict[str, bytes] = {}

    def recorded(p: str, data: bytes) -> bool:
        digest = blob_sha(data)
        return any(digest in hand_edit_record.blobs(h, p) | hand_edit_record.accepted_blobs(h, p) for h in homes)

    for p in judged:
        data = _landing_bytes(root, p, given)
        if data is not None:
            left[p] = data
        elif head.entry(p) is not None and not any(p in hand_edit_record.deleted_paths(h) for h in homes):
            out.add(p)
    created = [p for p in left if head.entry(p) is None and p not in journaled]
    written = set(own_bytes(created)) if created and own_bytes is not None else set()
    sourced = _work_entry_images(root, run_id, left)
    if set(created) - written:
        in_folder = set(hand_edit_record.new_in_folders(root, run_id))
        for p in sorted(set(created) - written):
            entry = union.paths.get(p)
            kept = entry is not None and entry.source == "kept" and entry.image == left[p]
            if (kept or p in in_folder) and not hand_edit_record.held_by_another(root, run_id, session_id, p):
                written.add(p)
                if created_in_folder is not None and p in in_folder:
                    created_in_folder.append(p)
    for p, data in left.items():
        tip = (head.head_bytes(p) or b"") if head.entry(p) is not None else b""
        if p in written or (head.entry(p) is not None and _lf(tip) == _lf(data)):
            continue
        if p in sourced and (_lf(sourced[p]) == _lf(data) or not whole and p in given and not _beyond(tip, sourced[p], data)):
            continue
        tree = _landing_bytes(root, p, {}) if not whole and p in given else None
        if recorded(p, data) or (tree is not None and recorded(p, tree) and not _beyond(tip, tree, data)):
            if claimants(root, run_id, p, tip, data):
                out.add(p)
            continue
        if any(cli_write_claim.holds(root, h, p, data, head.entry(p)) for h in homes):
            if claimants(root, run_id, p, tip, data):
                out.add(p)
            elif by_claim is not None:
                by_claim.add(p)
            continue
        entry = union.paths.get(p)
        if entry is None or entry.image is None or (p not in journaled and entry.source not in _PROVEN_SOURCES):
            # invariant: a journaled path whose own image was refused would land its whole file.
            out.add(p)
        elif whole and _lf(entry.image) != _lf(data):
            out.add(p)
        elif not whole and p in given and _beyond(tip, entry.image, data):
            out.add(p)
    return out


def _listed(path: str, base: bytes, data: Optional[bytes]) -> List[str]:
    """``-``/``+`` rows of every line by which ``data`` differs from ``base``."""
    if b"\0" in base or b"\0" in (data or b""):
        return [f"{path}: binary, {len(data or b'')} bytes"]
    old, new = _lf(base).splitlines(), _lf(data or b"").splitlines()
    rows: List[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag != "equal":
            rows += [f"- {path}:{i + 1}: {old[i].decode('utf-8', 'replace')}" for i in range(i1, i2)]
            rows += [f"+ {path}:{j + 1}: {new[j].decode('utf-8', 'replace')}" for j in range(j1, j2)]
    more = len(rows) - LISTED_LINES_MAX
    return rows[:LISTED_LINES_MAX] + ([f"{path}: {more} more; all of them: git diff HEAD -- {path}"] if more > 0 else [])


def _declared_at_stage(root: Path, run_id: Optional[str], path: str) -> bool:
    """Whether the run's stage looked at ``path``; True without a stage record, which says nothing about it."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _json_doc

    baseline = _json_doc(record_dir(root, str(run_id)) / "manifest.json").get("write_baseline")
    return not isinstance(baseline, dict) or path in baseline


def remedy(
    root: Path, run_id: Optional[str], paths: Collection[str], union=None, *,
    landing: Optional[Mapping[str, bytes]] = None, snapshot: Optional[Mapping[str, str]] = None,
    whole_route: bool = False,
) -> str:
    """The lines of ``paths`` no record shows the run wrote, the one call that accepts exactly them, and, for a path
    a peer claims, that peer in place of the call. ``snapshot`` (``snapshot_id``, ``snapshot_run_id``) names
    the frozen set the bytes come from. ``whole_route`` marks a route that commits whole files: for a path that also
    holds the run's own lines the text first names the route that lands only those."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import hand_edit_record
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    names = sorted(paths)
    head = HeadView(root, names)
    rows: List[str] = []
    accept: Dict[str, str] = {}
    held: Dict[str, Tuple[str, ...]] = {}
    split: List[str] = []
    for p in names:
        data = _landing_bytes(root, p, landing or {})
        tip = (head.head_bytes(p) or b"") if head.entry(p) is not None else b""
        entry = union.paths.get(p) if union is not None else None
        image = entry.image if entry is not None else None
        base = image if image is not None and data is not None and _lf(image) != _lf(data) else tip
        rows += _listed(p, base, data) if data is not None else [f"- {p}: the whole file, deleted"]
        if whole_route and base is not tip and _lf(base) != _lf(tip):
            split.append(p)
        peers = claimants(root, str(run_id), p, tip, data) if data is not None else ()
        if peers:
            held[p] = peers
        else:
            accept[p] = DELETED if data is None else blob_sha(data)
    text = f"no record of this run wrote {', '.join(names)}. {hand_edit_record.shell_edit_note(root, run_id, names)}"
    text += "\nUnrecorded lines:\n" + "\n".join(rows)
    if split:
        text += (
            f"\nTo land only the run's own lines of {', '.join(split)} and leave the rest in the tree: "
            "send this call's params to dispatch.land_run."
        )
    undeclared = [p for p in accept if accept[p] != DELETED and head.entry(p) is None and not _declared_at_stage(root, run_id, p)]
    if undeclared:
        text += (
            f"\n{', '.join(undeclared)}: new and not declared by the run, so whether its own shell command made it is not recorded."
        )
    for p, peers in held.items():
        text += f"\n{p}: claimed by {', '.join(peers)}; land that run first, then re-land."
    if accept:
        call = {"run_id": run_id, "hand_edit_paths": sorted(accept), "accept_blobs": accept, **(snapshot or {})}
        text += (
            f"\n{'Or, if' if split else 'If'} the lines of {', '.join(sorted(accept))} are the run's own, accept exactly these and re-land: "
            f"coordinator-invoke dispatch.restore_evicted '{json.dumps(call, separators=(',', ':'))}'"
        )
    return text
