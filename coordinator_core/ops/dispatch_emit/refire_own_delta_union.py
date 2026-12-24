"""The union of a run's recorded writes across every attempt, each path imaged as HEAD plus only the run's change.

``own_delta_union`` reads, over the run and its ``resumed_from`` chain, the run's ``kept.json`` blobs,
``withheld-own-delta.json``, ``evicted.json`` blobs, write prints and own-edit journal, and images each named path
through ``own_delta_live.derive_own_delta`` so a peer's hunk never rides along. A path whose worktree file is
absent (evicted, not yet restored) is imaged from its recorded blob when HEAD does not track it, or from the
withheld delta blob when HEAD does. Never raises; reads only the chain's record files and the named paths.

``credit_review_rewords`` then reads the run's review ledgers and the worktree, to carry an applied review reword.
"""
from __future__ import annotations

import difflib
import json
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SOURCE_KEPT = "kept"
SOURCE_WITHHELD = "withheld"
SOURCE_EVICTED = "evicted"
SOURCE_PRINT = "write-print"
SOURCE_JOURNAL = "journal"
SOURCE_ADOPTED = "adopted"

_RANK = {
    SOURCE_KEPT: 0, SOURCE_WITHHELD: 1, SOURCE_EVICTED: 2, SOURCE_PRINT: 3, SOURCE_JOURNAL: 4, SOURCE_ADOPTED: 5,
}


@dataclass(frozen=True)
class UnionEntry:
    """One path of the union: ``image`` is HEAD's LF bytes plus only the run's change (None in ``Union.refused``,
    where ``reason`` names why); ``blob`` the recorded blob sha behind it, if any; ``source`` the record that named
    the path; ``run_id`` the attempt whose record holds it; ``unheld`` holds the worktree lines rewriting the
    run's own lines that no record naming this run as writer holds, so the landing refuses the path unless
    ``image`` comes to hold them."""

    path: str
    image: Optional[bytes]
    blob: Optional[str]
    source: str
    run_id: str
    reason: str = ""
    unheld: Tuple[bytes, ...] = ()


@dataclass
class Union:
    """``paths``: imaged entries; ``refused``: named paths with no image and a reason; ``unreadable``: present
    chain records (kept.json / evicted.json) that did not parse, which credit no path."""

    paths: Dict[str, UnionEntry] = field(default_factory=dict)
    refused: Dict[str, UnionEntry] = field(default_factory=dict)
    unreadable: List[str] = field(default_factory=list)


def _candidates(root: Path, run_ids: List[str], unreadable: List[str]) -> Dict[str, List[Tuple[int, int, str, str, Optional[str], Path]]]:
    """``{path: [(run index, source rank, source, run id, blob sha | None, record dir), ...]}``."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _evicted_blobs, _kept_blobs, _unreadable_record
    from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta
    from coordinator_core.ops.dispatch_emit.own_delta_live import _norm

    out: Dict[str, List[Tuple[int, int, str, str, Optional[str], Path]]] = {}
    seen_dirs: set = set()

    def add(index: int, source: str, rid: str, rel: object, blob: Optional[str], home: Path) -> None:
        path = _norm(rel)
        if path and not path.startswith("scratch/"):
            out.setdefault(path, []).append((index, _RANK[source], source, rid, blob, home))

    for index, rid in enumerate(run_ids):
        try:
            home = record_dir(root, rid)
        except ValueError:
            continue
        if home in seen_dirs:
            continue
        seen_dirs.add(home)
        bad = _unreadable_record(home)
        if bad is not None:
            unreadable.append(str(bad))
        else:
            for rel, blob in _kept_blobs(home).items():
                add(index, SOURCE_KEPT, rid, rel, blob, home)
            for rel, blob in _evicted_blobs(home).items():
                add(index, SOURCE_EVICTED, rid, rel, blob, home)
        for rel, blob in recorded_own_delta(root, rid).items():
            add(index, SOURCE_WITHHELD, rid, rel, blob, home)
        for rel, blob in (run_write_prints.read(root, rid) or {}).items():
            if blob:
                add(index, SOURCE_PRINT, rid, rel, blob, home)
        for rel in own_edit_journal.entries(home):
            add(index, SOURCE_JOURNAL, rid, rel, None, home)
    return out


def _read_blob(root: Path, blob: Optional[str], home: Path) -> Optional[bytes]:
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _recorded_bytes

    return _recorded_bytes(root, blob, home) if blob else None


def _fallback(root: Path, path: str, cands: list, head, delta_reason: str) -> Tuple[Optional[bytes], Optional[str], str]:
    """``(image, blob, reason)`` for a path ``derive_own_delta`` could not image: an absent worktree file takes its
    recorded blob (HEAD-absent path) or its withheld delta blob (HEAD-tracked path); a present, HEAD-absent file
    that is byte-equal to the recorded blob is the run's own whole file."""
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    in_head = head.entry(path) is not None
    head_raw = head.head_bytes(path) if in_head else None
    try:
        worktree: Optional[bytes] = (root / path).read_bytes()
    except OSError:
        worktree = None
    if in_head and head_raw is None:
        return None, None, "HEAD's blob is unreadable"
    ordered = sorted(cands, key=lambda c: (c[0], -c[1]))
    if in_head:
        pool = [c for c in ordered if c[2] == SOURCE_WITHHELD and c[4]]
        if worktree is not None or not pool:
            return None, None, delta_reason or "the path is tracked at HEAD, absent from the worktree and has no withheld delta blob"
    else:
        pool = [c for c in ordered if c[4]]
        if not pool:
            return None, None, delta_reason or "no recorded blob names the path's bytes"
    for _idx, _rank, _source, _rid, blob, home in pool:
        raw = _read_blob(root, blob, home)
        image = _image_form(root, path, raw, head_raw) if raw is not None else None
        if image is None:
            continue
        if worktree is not None:
            live = _image_form(root, path, worktree, head_raw)
            if live != image:
                continue
        return image, blob, ""
    return None, None, delta_reason or "no recorded blob is readable as an LF image"


def _unclaimed(root: Path, run_id: str, path: str, tip: bytes, post: bytes) -> bool:
    """True when the peer claims over ``post`` are all readable and name no span and no deletion."""
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    claims = peer_claims(root, run_id, path, tip, post)
    return not (claims.unreadable or claims.deleted or claims.spans)


def unclaimed_paths(root: Path, run_id: str, paths: List[str]) -> List[str]:
    """The ``paths`` on which no readable peer claim names a span or a deletion. A path that cannot be judged is
    returned too, so the recorded-hunk gate still reads it. Never raises."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    out: List[str] = []
    for path in paths:
        try:
            head_raw = HeadView(root, [path]).head_bytes(path)
            tip = _image_form(root, path, head_raw, head_raw) if head_raw is not None else b""
            live = _image_form(root, path, (root / path).read_bytes(), head_raw)
            if tip is not None and live is not None:
                claims = peer_claims(root, run_id, path, tip, live)
                if claims.spans or claims.deleted:
                    continue
        except Exception:  # noqa: BLE001 -- an unjudgeable path stays gated
            pass
        out.append(path)
    return out


def _added(tip: bytes, other: bytes) -> set:
    return set(other.splitlines(True)) - set(tip.splitlines(True))


def _own_line_rewords(tip: bytes, image: bytes, live: bytes) -> Tuple[bytes, Tuple[bytes, ...], Tuple[bytes, ...]]:
    """``(image plus the fitting ``live`` hunks, fitting lines, unfitting lines)`` over the hunks of ``live`` that
    replace lines ``image`` adds over ``tip``. A hunk fits when it adds no line (a re-wrap of the same words may
    add lines); a pure deletion is neither. Every other hunk of ``live`` is left out."""
    own = _added(tip, image)
    old, new = image.splitlines(True), live.splitlines(True)
    out: List[bytes] = []
    fitting: List[bytes] = []
    unfitting: List[bytes] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(old[i1:i2])
            continue
        step = 1 if i2 - i1 == j2 - j1 else max(i2 - i1, j2 - j1)
        for at in range(0, max(i2 - i1, j2 - j1), step):
            was, now = old[i1:i2][at:at + step], new[j1:j2][at:at + step]
            mine = bool(was) and set(was) <= own
            fits = bool(now) and (len(now) <= len(was) or b"".join(now).split() == b"".join(was).split())
            out.extend(now if mine and fits else was)
            if mine:
                (fitting if fits else unfitting).extend(now)
    return b"".join(out), tuple(fitting), tuple(unfitting)


def _whole_own_worktree(
    root: Path, run_id: str, path: str, cands: list, head, image: bytes, homes: List[Path]
) -> Optional[Tuple[bytes, Tuple[bytes, ...]]]:
    """``(image, unheld)`` for an ``image`` that lags the newest attempt's record of the worktree, when no peer
    claims a span of it: the whole worktree image when the EM accepted, or a row claimed, exactly these bytes in one of ``homes``,
    or for a matching withheld own-delta blob; its fitting ``_own_line_rewords`` for a matching write print that a
    journaled whole-file write or an EM hand-edit record also holds; for any other matching write print, or a
    matching ``kept.json`` post-checkpoint blob, ``image`` unchanged with every rewrite of the run's own lines
    ``unheld``; None otherwise. A kept chunk blob and the measured record are snapshots of the shared tree that
    name no writer, so neither credits a line."""
    from coordinator_core.ops.dispatch_emit import cli_write_claim, hand_edit_record, kept_work, own_edit_journal
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_live import _whole_write_holds

    newest = min(c[0] for c in cands)
    pool = [
        c for c in cands
        if c[0] == newest and c[4] and (
            c[2] in (SOURCE_WITHHELD, SOURCE_PRINT)
            or (c[2] == SOURCE_KEPT and c[4] in (
                blob for rel, blob in kept_work.read(c[5])[kept_work.POST_CHECKPOINT_KEY].items()
                if kept_work._norm(rel) == path
            ))
        )
    ]
    head_raw = head.head_bytes(path) if head.entry(path) is not None else None
    try:
        worktree = (root / path).read_bytes()
    except OSError:
        return None
    live = _image_form(root, path, worktree, head_raw)
    tip = _image_form(root, path, head_raw, head_raw) if head_raw is not None else b""
    if live is None or tip is None or live == image:
        return None
    digest = kept_work.blob_sha(worktree)
    if any(
        digest in hand_edit_record.accepted_blobs(home, path)
        or cli_write_claim.holds(root, home, path, worktree, head.entry(path))
        for home in homes
    ):
        return (live, ()) if _unclaimed(root, run_id, path, tip, live) else None
    order = (SOURCE_WITHHELD, SOURCE_PRINT, SOURCE_KEPT)
    for _idx, _rank, source, _rid, blob, home in sorted(pool, key=lambda c: order.index(c[2])):
        if source != SOURCE_PRINT or blob != kept_work.blob_sha(worktree):
            raw = _read_blob(root, blob, home)
            if raw is None or _image_form(root, path, raw, head_raw) != live:
                continue
        if not _unclaimed(root, run_id, path, tip, live):
            return None
        if source == SOURCE_WITHHELD:
            return live, ()
        reworded, fitting, unfitting = _own_line_rewords(tip, image, live)
        if source == SOURCE_PRINT and (
            blob in hand_edit_record.blobs(home, path)
            or _whole_write_holds(own_edit_journal.entries(home).get(path, []), worktree, head_raw is not None)
        ):
            return reworded, unfitting
        return image, fitting + unfitting
    return None


def _verified_rewords(root: Path, sidecars: List[str]) -> Dict[str, List[Tuple[bytes, bytes]]]:
    """``{path: [(before, after)]}`` of the verified applied rows of the stamped review ledgers ``sidecars``."""
    from coordinator_core.ops.review_findings_ledger import read_ledger

    out: Dict[str, List[Tuple[bytes, bytes]]] = {}
    for rel in dict.fromkeys(sidecars):
        ledger = read_ledger(root / rel)
        if ledger is None or not ledger[0]:
            continue
        for row in ledger[1]:
            before, after, path = row.get("before"), row.get("after"), row.get("file")
            if row.get("verified") is not True or row.get("out_of_ask") is True or row.get("status") not in (None, "applied"):
                continue
            if isinstance(before, str) and before and isinstance(after, str) and isinstance(path, str):
                out.setdefault(path.replace("\\", "/").removeprefix("./"), []).append(
                    (before.replace("\r\n", "\n").encode("utf-8"), after.replace("\r\n", "\n").encode("utf-8"))
                )
    return out


def _reworded(image: bytes, worktree: bytes, before: bytes, after: bytes) -> bytes:
    """``image`` with ``before`` replaced by ``after``, only when ``before`` occurs once and the lines the
    replacement produces stand whole in ``worktree``; else ``image`` unchanged."""
    if image.count(before) != 1:
        return image
    at = image.find(before)
    new = image[:at] + after + image[at + len(before):]
    start = new.rfind(b"\n", 0, at) + 1
    end = new.find(b"\n", at + len(after))
    if not after and before in worktree:
        return image
    if end < 0:
        return new if (b"\n" + worktree).endswith(b"\n" + new[start:]) else image
    return new if b"\n" + new[start:end + 1] in b"\n" + worktree else image


def _reword_all(image: bytes, worktree: bytes, pairs: List[Tuple[bytes, bytes]]) -> bytes:
    """``image`` with each pair applied by ``_reworded``. Pairs that fail alone (two rewords of one line) are then
    tried together, kept only when every line they produce is a line of ``worktree``."""
    held = []
    for before, after in pairs:
        new = _reworded(image, worktree, before, after)
        if new == image:
            held.append((before, after))
        image = new
    together = image
    for before, after in held:
        if together.count(before) == 1 and (after or before not in worktree):
            together = together.replace(before, after)
    produced = set(together.splitlines(True)) - set(image.splitlines(True))
    return together if produced <= set(worktree.splitlines(True)) else image


def review_sidecar_paths(root: Path, run_id: str, params: Optional[dict]) -> List[str]:
    """Repo-relative review sidecar paths of the run: the landing's ``inline_review`` wave sidecars and
    integration sidecar, else those of the run outcome."""
    from coordinator_core.ops._path_guard import safe_id

    inline = params.get("inline_review") if params else None
    if not isinstance(inline, dict):
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_outcome

        outcome = read_run_outcome(root, run_id)
        inline = outcome.get("inline_review") if isinstance(outcome, dict) else None
    if not isinstance(inline, dict):
        return []
    out = [p for p in inline.get("wave_sidecar_paths") or () if isinstance(p, str)]
    integration = inline.get("integration")
    if isinstance(integration, dict) and isinstance(integration.get("sidecar"), str):
        out.append(integration["sidecar"])
    session = (params or {}).get("session_id")
    stem = inline.get("integration_stem")
    if isinstance(session, str) and isinstance(stem, str) and safe_id(session) and safe_id(stem):
        out.append(f".coordinator-local/subagent-share/{session}/{stem}.md")
    return out


def credit_review_rewords(root: Path, union: Union, sidecars: List[str]) -> Union:
    """``union`` with each image carrying the rewords the run's review ledgers record as applied. Only the
    ledger's own text enters an image, so a peer's edit to the same line never does. Never raises."""
    try:
        rewords = _verified_rewords(root, sidecars)
        for path, pairs in rewords.items():
            entry = union.paths.get(path)
            if entry is None or entry.image is None:
                continue
            try:
                worktree = (root / path).read_bytes().replace(b"\r\n", b"\n")
            except OSError:
                continue
            image = _reword_all(entry.image, worktree, pairs)
            if image != entry.image:
                union.paths[path] = replace(entry, image=image)
    except Exception as exc:  # noqa: BLE001 -- an unreadable ledger credits no reword
        union.unreadable.append(f"review rewords not credited: {type(exc).__name__}: {exc}")
    return union


def unheld_additions(root: Path, union: Union, paths) -> Dict[str, str]:
    """``{path: quoted lines}`` for each of ``paths`` with an ``unheld`` line its image still holds fewer times
    than its worktree file does."""
    out: Dict[str, str] = {}
    for path in sorted(paths):
        entry = union.paths.get(path)
        if entry is None or not entry.unheld or entry.image is None:
            continue
        try:
            worktree = (root / path).read_bytes().replace(b"\r\n", b"\n")
        except OSError:
            continue
        held, live = Counter(entry.image.splitlines(True)), Counter(worktree.splitlines(True))
        missing = [line for line in entry.unheld if held[line] < live[line]]
        if missing:
            out[path] = ", ".join(repr(line.decode("utf-8", "replace").strip()[:80]) for line in missing)
    return out


def _record_dirs(root: Path, run_ids: List[str]) -> List[Path]:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    out: List[Path] = []
    for rid in run_ids:
        try:
            out.append(record_dir(root, rid))
        except ValueError:
            continue
    return out


def _first_attempt_blobs(root: Path, run_id: str, path: str) -> List[Tuple[str, bytes]]:
    """``[(name, LF bytes)]`` of the first attempt's write baseline and pre-stage blobs of ``path``."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, stage_dirt_snapshot
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    first = ([run_id, *_resumed_chain(root, run_id)])[-1]
    out: List[Tuple[str, bytes]] = []
    for home in _record_dirs(root, [first]):
        sha = (halted_hunk_attribution._baseline(root, first) or {}).get(path)
        got = read_object(resolve_git_common_dir(root), sha) if sha else None
        if got is not None and got[0] == "blob":
            out.append(("write baseline", got[1].replace(b"\r\n", b"\n")))
        pre = stage_dirt_snapshot.pre_stage_blobs(home).get(path)
        raw = stage_dirt_snapshot.pre_stage_bytes(home, pre) if pre else None
        if raw is not None:
            out.append(("pre-stage blob", raw.replace(b"\r\n", b"\n")))
    return out


def unrecorded_listing(root: Path, union: Union, run_id: str, paths, limit: Optional[int] = None) -> str:
    """Refusal text naming every line by which each of ``paths`` differs from its union image (``+`` a worktree
    line no record holds, numbered in the worktree; ``-`` an image line the worktree lacks, numbered in the image),
    whether the first attempt's write baseline or pre-stage blob already had that difference, and the one
    ``dispatch.restore_evicted`` call that accepts exactly the listed bytes. A path a peer claims is listed and
    left out of the call. ``limit`` caps the lines shown per path. '' when no path differs. Never raises."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import hand_edit_record
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    rows: List[str] = []
    accept: Dict[str, str] = {}
    for path in sorted(paths):
        try:
            entry = union.paths.get(path)
            if entry is None or entry.image is None:
                continue
            head_raw = HeadView(root, [path]).head_bytes(path)
            tip = _image_form(root, path, head_raw, head_raw) if head_raw is not None else b""
            worktree = (root / path).read_bytes()
            live = _image_form(root, path, worktree, head_raw)
            if live is None or tip is None or live == entry.image:
                continue
            firsts = _first_attempt_blobs(root, run_id, path)
            held, new = entry.image.splitlines(True), live.splitlines(True)
            head_count = Counter(tip.splitlines(True))
            found: List[str] = []
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, held, new, autojunk=False).get_opcodes():
                if tag == "equal":
                    continue
                changed = [("-", i, held[i]) for i in range(i1, i2)] + [("+", j, new[j]) for j in range(j1, j2)]
                for sign, at, line in changed:
                    names = []
                    for name, raw in firsts:
                        count = Counter(raw.splitlines(True))[line]
                        if (count > head_count[line]) if sign == "+" else (count < head_count[line]):
                            names.append(name)
                    text = line.decode("utf-8", "replace").rstrip("\n")[:120]
                    already = f"already in the first attempt's {' and '.join(names)}" if names else (
                        "not in the first attempt's write baseline or pre-stage blob"
                    )
                    found.append(f"{sign} {path}:{at + 1}: {text!r} ({already})")
            rows.extend(found[:limit])
            if limit is not None and len(found) > limit:
                rows.append(f"{path}: {len(found) - limit} more")
            if found and _unclaimed(root, run_id, path, tip, live):
                accept[path] = blob_sha(worktree)
            elif found:
                rows.append(f"{path}: a peer run claims lines of it, so it cannot be accepted")
        except Exception as exc:  # noqa: BLE001 -- an unlistable path offers no acceptance
            rows.append(f"{path}: lines not listed ({type(exc).__name__}: {exc})")
    if not rows:
        return ""
    text = "\nUnrecorded lines:\n" + "\n".join(rows)
    if accept:
        call = json.dumps(
            {"run_id": run_id, "hand_edit_paths": sorted(accept), "accept_blobs": accept}, separators=(",", ":")
        )
        text += (
            f"\n{hand_edit_record.shell_edit_note(root, run_id, sorted(accept))}"
            "\nTo accept exactly these lines as the run's own, then re-land: "
            f"coordinator-invoke dispatch.restore_evicted '{call}'"
        )
    return text


def own_delta_union(root: Path, run_id: str) -> Union:
    """The run's recorded writes over its chain, each imaged as HEAD plus only the run's change.

    ``paths`` holds an image per path; ``refused`` names a path no image could be derived for (a peer hunk
    overlapping the run's, an unreadable base) with its reason; ``unreadable`` names a present chain record that
    did not parse. Precedence of the recorded source, newest first: journal / write prints, evicted, withheld, kept;
    the run's own record outranks a predecessor's. Never raises."""
    result = Union()
    try:
        root = Path(root)
        if not run_id:
            return result
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import hand_edit_record
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain
        from coordinator_core.ops.dispatch_emit.own_delta_live import derive_own_delta

        run_ids = [run_id, *(p for p in _resumed_chain(root, run_id) if safe_id(p))]
        cands = _candidates(root, run_ids, result.unreadable)
        for path, spec in hand_edit_record.adopted_blobs(root, run_id).items():
            if (root / path).is_file():
                cands.setdefault(path, []).append(
                    (0, _RANK[SOURCE_ADOPTED], SOURCE_ADOPTED, run_id, spec.get("blob"), record_dir(root, run_id))
                )
        chosen: Dict[str, tuple] = {path: min(items, key=lambda c: (c[0], -c[1])) for path, items in cands.items()}
        by_run: Dict[str, List[str]] = {}
        for path, pick in chosen.items():
            by_run.setdefault(pick[3], []).append(path)
        head = HeadView(root, list(chosen))
        homes = _record_dirs(root, run_ids)
        for rid, paths in by_run.items():
            derived = derive_own_delta(root, rid, paths)
            for path in paths:
                _idx, _rank, source, _rid, blob, _home = chosen[path]
                delta = derived.get(path)
                if delta is not None and delta.image is not None:
                    whole = _whole_own_worktree(root, rid, path, cands[path], head, delta.image, homes)
                    image, unheld = whole if whole is not None else (delta.image, ())
                    result.paths[path] = UnionEntry(path, image, blob, source, rid, unheld=unheld)
                    continue
                reason = delta.reason if delta is not None else "own delta unavailable"
                image, got_blob, why = (
                    _fallback(root, path, cands[path], head, reason) if source != SOURCE_ADOPTED else (None, None, reason)
                )
                if image is not None:
                    result.paths[path] = UnionEntry(path, image, got_blob or blob, source, rid)
                else:
                    result.refused[path] = UnionEntry(path, None, blob, source, rid, why)
    except Exception as exc:  # noqa: BLE001 -- an unreadable chain names no own delta
        result.unreadable.append(f"own delta union unavailable: {type(exc).__name__}: {exc}")
    return result
