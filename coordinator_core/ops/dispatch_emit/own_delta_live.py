"""A run's own image of a path, derived at use from its journaled writes plus the live tree.

``derive_own_delta`` answers "what bytes are this run's own change to this path now" for the paths a caller
names from the run's own records. A path held by the run's source-only result is measured from its work-entry
bytes and no other rule applies. Otherwise, rules, first match decides: (0) the worktree
bytes the EM accepted whole are the run's own while no peer claims a line of them, and a path a stage of the run's chain adopted
(``hand_edit_record.adopted_blobs``) is the adopted bytes on HEAD plus the edits journaled since; (1) a path absent from the run's base tree
(its record dir's base sha, resumed chain included) and present in the worktree is a new file whose whole LF
worktree image is the run's own, whichever leg wrote it; (2) journaled edits replay onto HEAD (for a path the
caller declares, the worktree's bytes also win for every changed block no peer claims, unless the journal opens
with a whole-file write); (3) the write
baseline's pre->post merge onto HEAD; (4) the recorded
``withheld-own-delta.json`` blob, only while its added lines are still in the worktree. Rules (3) and (4) first
subtract the hunks other live or paused runs claim (``own_delta_peer_claims``) and refuse when a peer's claim
is unreadable or overlaps the run's own hunk.

Invariants: a path the caller does not name is never read; the tree is never scanned for untracked files, so a
peer's new file stays out; one batched HEAD read per call and no process spawn; never raises, every failure is
an ``OwnDelta`` with ``image=None`` and a ``reason``.
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

SOURCE_NEW_FILE = "new-file"
SOURCE_JOURNAL = "journal"
SOURCE_BASELINE = "baseline"
SOURCE_RECORDED = "recorded"
SOURCE_FLOOR = "declared-floor"
SOURCE_ENTRY = "work-entry"
SOURCE_ADOPTED = "adopted"
_BASELINE_EQUALS_HEAD = "the baseline equals HEAD"
_NO_REPLAY = "the journaled edits do not replay onto HEAD"


@dataclass(frozen=True)
class OwnDelta:
    """One path's own image: ``image`` is HEAD's LF bytes plus only the run's change (a new file's whole LF
    image), None when no own delta can be named. ``source`` is the rule that produced the image, or the last
    rule consulted (``recorded``) when ``image`` is None; ``reason`` says why an image is absent."""

    path: str
    image: Optional[bytes]
    source: str
    reason: str = ""


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _lf(text: str) -> bytes:
    return text.encode("utf-8").replace(b"\r\n", b"\n")


class _Run:
    """Per-call reads shared by every path: HEAD, baseline, journal, base-absence and the recorded blob map."""

    def __init__(self, root: Path, run_id: str, paths: List[str]) -> None:
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, hand_edit_record, own_edit_journal
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        self.root = root
        self.run_id = run_id
        self.common = resolve_git_common_dir(root)
        self.head = HeadView(root, paths)
        self.baseline = halted_hunk_attribution._baseline(root, run_id) or {}
        try:
            self.rdir: Optional[Path] = record_dir(root, run_id)
        except ValueError:
            self.rdir = None
        self.journal = own_edit_journal.entries(self.rdir) if self.rdir is not None else {}
        self.adopted = hand_edit_record.adopted_blobs(root, run_id)
        self.base_blobs: Dict[str, List[str]] = {}
        self.base_absent = self._base_absent(paths)
        self._recorded: Optional[Dict[str, str]] = None
        self._homes: Optional[List[Path]] = None
        self.claim_cache: dict = {}

    def _base_absent(self, paths: List[str]) -> set:
        """The ``paths`` present in none of the chain's base trees; empty when no base resolves or one is unreadable."""
        from coordinator_core.ops.dispatch_emit import landing_halted_view, land_run

        ids = land_run._chain_run_ids(self.root, self.run_id) or [self.run_id]
        bases = []
        for rid in ids:
            try:
                from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

                base = land_run._chain_run_base(record_dir(self.root, rid))
            except ValueError:
                continue
            if base is not None and base not in bases:
                bases.append(base)
        if not bases:
            return set()
        present: set = set()
        for base in bases:
            found = landing_halted_view.tree_entries(self.root, base, paths)
            if found is None:
                return set()
            present.update(found)
            for p, entry in found.items():
                self.base_blobs.setdefault(p, []).append(entry[1])
        return {p for p in paths if p not in present}

    def accepts(self, path: str, worktree: bytes) -> bool:
        """True when the EM accepted, or a row claimed as its CLI's output, exactly these bytes of ``path`` for a run
        of the chain."""
        from coordinator_core.ops.dispatch_emit import cli_write_claim, hand_edit_record
        from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

        if self._homes is None:
            self._homes = [
                h for h in hand_edit_record.chain_homes(self.root, self.run_id)
                if (h / hand_edit_record.HAND_EDITS_FILE).is_file() or (h / cli_write_claim.CLI_WRITES_FILE).is_file()
            ]
        return any(
            blob_sha(worktree) in hand_edit_record.accepted_blobs(h, path)
            or cli_write_claim.holds(self.root, h, path, worktree, self.head.entry(path))
            for h in self._homes
        )

    def recorded_blob(self, path: str) -> Optional[bytes]:
        from coordinator_core.git.git_objects import read_object
        from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

        if self._recorded is None:
            self._recorded = {}
            try:
                doc = json.loads((self.rdir / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))  # type: ignore[operator]
            except (OSError, ValueError, TypeError):
                doc = None
            specs = doc.get("paths") if isinstance(doc, dict) else None
            for rel, spec in (specs.items() if isinstance(specs, dict) else ()):
                blob = spec.get("blob") if isinstance(spec, dict) else None
                if isinstance(rel, str) and isinstance(blob, str) and blob:
                    self._recorded[_norm(rel)] = blob
        sha = self._recorded.get(path)
        got = read_object(self.common, sha) if sha else None
        return got[1] if got is not None and got[0] == "blob" else None


def _held(entry: dict, worktree: bytes) -> bool:
    """True when a journaled edit's new text is in the worktree; a deletion is held once its old text is gone."""
    new = _lf(entry.get("new", ""))
    if new:
        return new in worktree
    old = _lf(entry.get("old", ""))
    return not old or old not in worktree


def _block_spans(image: bytes, entries: List[dict]) -> List[Tuple[int, int]]:
    """``(first line, end line)`` of every place a journaled edit's new text sits in ``image``."""
    spans: List[Tuple[int, int]] = []
    for entry in entries:
        new = _lf(entry.get("new", ""))
        if not new:
            continue
        at = image.find(new)
        while at != -1:
            spans.append((image.count(b"\n", 0, at), image.count(b"\n", 0, at + len(new) - 1) + 1))
            at = image.find(new, at + len(new))
    return spans


def _worktree_wins_in_blocks(
    journal_image: bytes, worktree: bytes, entries: List[dict], peer_spans: Optional[Callable] = None
) -> Tuple[Optional[bytes], str]:
    """``journal_image`` with the worktree's lines swapped in wherever they differ inside a journaled block.

    ``peer_spans`` None returns ``journal_image``: for an Edit only the journaled text is proof of a line. A callable
    returning ``(spans, refusal)`` (the peer claims over ``worktree``) makes a change outside the journaled blocks
    the run's own too, minus the blocks wholly inside a peer span; ``(None, reason)`` when a claim is unreadable or a
    change is only partly inside a peer span."""
    if peer_spans is None or journal_image == worktree:
        return journal_image, ""
    spans = _block_spans(journal_image, entries)
    old_lines = journal_image.splitlines(keepends=True)
    new_lines = worktree.splitlines(keepends=True)
    out: List[bytes] = []
    claims = None
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(old_lines[i1:i2])
        elif any((i1 < end and i2 > start) or (i1 == i2 and start <= i1 <= end) for start, end in spans):
            out.extend(new_lines[j1:j2])
        else:
            if claims is None:
                claims = peer_spans()
                if claims[0] is None:
                    return None, claims[1]
            hit = _peer_hits(claims[0], j1, j2)
            if not hit:
                out.extend(new_lines[j1:j2])
            elif j2 > j1 and any(s[0] <= j1 and j2 <= s[1] for s in hit):
                out.extend(old_lines[i1:i2])
            else:
                return None, f"peer hunk of {', '.join(sorted({s[2] for s in hit}))} overlaps the run's own"
    return b"".join(out), ""


def _peer_hits(spans: tuple, j1: int, j2: int) -> list:
    if j2 > j1:
        return [s for s in spans if s[0] < j2 and s[1] > j1]
    return [s for s in spans if s[0] < j1 < s[1]]


def _replay_standing(
    root: Path, path: str, raw: Optional[bytes], entries: List[dict], worktree: bytes, journal_only: bool, tracked: bool
) -> Tuple[Optional[bytes], List[dict]]:
    """``(image, entries used)`` of the journal replayed onto ``raw``, then of only its entries the worktree still
    holds; the image is None when neither replays."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    used = list(entries)
    if journal_only and used and used[0].get("kind") != own_edit_journal.KIND_WRITE:
        # an edit whose new text is gone and whose old text is back was undone; it is not replayed.
        standing = [e for e in used if _held(e, worktree) or _lf(e.get("old", "")) not in worktree]
        if own_edit_journal.replay(raw, standing, root=root, path=path) is not None:
            used = standing
    image = own_edit_journal.replay(raw, used, root=root, path=path)
    if image is None:
        used = [e for e in entries if _held(e, worktree)]
        # invariant: a rebuild from no entry is the starting text, never the run's image of a path it edited; one that
        # opens with a later whole-file write credits the run with every line others typed before that write.
        late = bool(used) and tracked and used[0] is not entries[0] and used[0].get("kind") == own_edit_journal.KIND_WRITE
        image = own_edit_journal.replay(raw, used, root=root, path=path) if used and not late else None
    return image, used


def _journal_image(
    root: Path,
    path: str,
    head_raw: Optional[bytes],
    entries: List[dict],
    worktree: bytes,
    peer_spans: Optional[Callable] = None,
    base_raw: Optional[bytes] = None,
) -> Tuple[Optional[bytes], str]:
    """The run's own image of ``path``: the journal replayed onto HEAD, or, given ``base_raw`` (the run's recorded
    base in LF form), replayed onto that base and its delta rebased onto HEAD so stage-time foreign hunks stay out.
    A journal that does not replay on the base falls back to the HEAD replay; a delta that collides with HEAD
    since the base is ``(None, reason)``, never a HEAD replay."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, parted_inserts

    if peer_spans is None:
        parted = parted_inserts.image(head_raw, entries, worktree, base_raw)
        if parted is not None:
            return parted, ""
    if base_raw is not None:
        based = _journal_image_on_base(root, path, head_raw, entries, worktree, peer_spans, base_raw)
        if based is not None:
            return based
    image, used = _replay_standing(root, path, head_raw, entries, worktree, peer_spans is None, head_raw is not None)
    if image is None:
        return None, _NO_REPLAY
    if used and used[0].get("kind") == own_edit_journal.KIND_WRITE:
        # invariant: a whole-file write makes every line one journaled block, so the worktree would win everywhere and
        # carry a peer's later hunks in the shared file; the replayed journal is the run's own image.
        return image, ""
    return _worktree_wins_in_blocks(image, worktree, used, peer_spans)


def _journal_image_on_base(
    root: Path,
    path: str,
    head_raw: Optional[bytes],
    entries: List[dict],
    worktree: bytes,
    peer_spans: Optional[Callable],
    base_raw: bytes,
) -> Optional[Tuple[Optional[bytes], str]]:
    """The journal replayed on ``base_raw`` and rebased onto HEAD; ``None`` when it does not replay on the base."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal, recorded_base
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    image, used = _replay_standing(root, path, base_raw, entries, worktree, peer_spans is None, head_raw is not None)
    if image is None:
        return None
    if used and used[0].get("kind") == own_edit_journal.KIND_WRITE:
        return image, ""
    own, why = _worktree_wins_in_blocks(image, worktree, used, peer_spans)
    if own is None:
        return None, why
    head_lf = _image_form(root, path, head_raw, head_raw) if head_raw is not None else b""
    if head_lf is None:
        return None, "HEAD has no LF form"
    rebased = recorded_base.rebase_onto_head(base_raw, own, head_lf)
    if rebased is None:
        return None, "the run's own delta collides with HEAD since its recorded base"
    return rebased, ""


def drops_standing(tip: bytes, image: bytes, live: bytes) -> bool:
    """True when ``image`` lacks a line of ``tip`` that ``live`` still holds in its place."""
    if image == live:
        return False
    lines, new = tip.splitlines(keepends=True), live.splitlines(keepends=True)
    held, there = Counter(image.splitlines(keepends=True)), Counter(new)
    if not any(there[line] > held[line] for line in set(lines)):
        return False
    kept = []
    for other in (image.splitlines(keepends=True), new):
        blocks = difflib.SequenceMatcher(None, lines, other, autojunk=False).get_matching_blocks()
        kept.append({i for at, _j, size in blocks for i in range(at, at + size)})
    return any(there[lines[i]] > held[lines[i]] for i in kept[1] - kept[0])


def _over_later_commits(
    run: _Run, path: str, tip_raw: Optional[bytes], image: bytes, live: bytes, entries: List[dict]
) -> Tuple[Optional[bytes], str]:
    """``image`` when it drops no line of the tip that the worktree still holds; else the run's change since its
    write baseline or base, merged onto the tip; ``(None, reason)`` when neither merges.

    invariant: a journaled whole-file write replays as the entire file, so a line committed after it would be
    deleted by the landing."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.own_delta_merge import apply_own_delta
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_edit_journal import KIND_WRITE

    if tip_raw is None or not any(e.get("kind") == KIND_WRITE for e in entries):
        return image, ""
    tip = _image_form(run.root, path, tip_raw, tip_raw)
    if tip is None or not drops_standing(tip, image, live):
        return image, ""
    gone = set(tip.splitlines(True)) - set(image.splitlines(True)) - set(live.splitlines(True))
    for sha in dict.fromkeys([run.baseline.get(path), *run.base_blobs.get(path, ())]):
        got = read_object(run.common, sha) if sha else None
        pre = _image_form(run.root, path, got[1], tip_raw) if got is not None and got[0] == "blob" else None
        merged = apply_own_delta(pre, image, tip) if pre is not None else None
        if merged is not None and not drops_standing(tip, merged, live) and not gone & set(merged.splitlines(True)):
            return merged, ""
    return None, "the run's journaled whole-file write is older than a commit whose lines it lacks, and the two do not merge"


def _peer_spans_reader(
    run: _Run, path: str, head_raw: Optional[bytes], worktree: bytes
) -> Callable[[], Tuple[Optional[tuple], str]]:
    """A reader of the peer spans over ``worktree``: ``(spans, "")``, or ``(None, reason)`` when a claim is unreadable or deleted."""

    def read() -> Tuple[Optional[tuple], str]:
        from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
        from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

        tip = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
        if tip is None:
            return None, "HEAD has no LF form"
        claims = peer_claims(run.root, run.run_id, path, tip, worktree, cache=run.claim_cache)
        if claims.unreadable or claims.deleted:
            return None, _unreadable_reason(claims)
        return claims.spans, ""

    return read


def _recorded_blocks_held(head_image: bytes, recorded: bytes, worktree: bytes) -> bool:
    """True when every line the recorded image adds over HEAD is in the worktree and every line it removes is gone."""
    old_lines = head_image.splitlines(keepends=True)
    new_lines = recorded.splitlines(keepends=True)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if j2 > j1 and b"".join(new_lines[j1:j2]) not in worktree:
            return False
        if i2 > i1 and tag == "delete" and b"".join(old_lines[i1:i2]) in worktree:
            return False
    return True


def _unreadable_reason(claims) -> str:
    if claims.unreadable:
        return f"peer {', '.join(claims.unreadable)} claim unreadable"
    if claims.deleted:
        return f"peer {', '.join(claims.deleted)} deleted text from the path, which is not claimable"
    return ""


def _subtract_peer_spans(pre: bytes, post: bytes, spans) -> Tuple[Optional[bytes], str]:
    """``post`` with each changed block wholly inside one peer span reverted to ``pre``'s lines; ``(None, reason)``
    when a changed block is only partly inside a peer span, or a peer span cuts a deletion."""
    old_lines = pre.splitlines(keepends=True)
    new_lines = post.splitlines(keepends=True)
    out: List[bytes] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(new_lines[j1:j2])
            continue
        if j2 > j1:
            hit = [s for s in spans if s[0] < j2 and s[1] > j1]
        else:
            hit = [s for s in spans if s[0] < j1 < s[1]]
        if not hit:
            out.extend(new_lines[j1:j2])
        elif j2 > j1 and any(s[0] <= j1 and j2 <= s[1] for s in hit):
            out.extend(old_lines[i1:i2])
        else:
            ids = ", ".join(sorted({s[2] for s in hit}))
            return None, f"peer hunk of {ids} overlaps the run's own"
    return b"".join(out), ""


def _baseline_image(
    run: _Run, path: str, pre_sha: Optional[str], head_raw: Optional[bytes], worktree: bytes
) -> Tuple[Optional[bytes], str]:
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.own_delta_merge import apply_own_delta
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    pre_raw = b""
    if pre_sha is not None:
        got = read_object(run.common, pre_sha)
        if got is None or got[0] != "blob":
            return None, "the baseline blob is unreadable"
        pre_raw = got[1]
    pre, post, tip = (
        _image_form(run.root, path, raw, head_raw) for raw in (pre_raw, worktree, head_raw if head_raw is not None else b"")
    )
    if pre is None or post is None or tip is None:
        return None, "an image has no LF form"
    if pre == tip:
        if head_raw is None:
            return post, ""
        return None, _BASELINE_EQUALS_HEAD + ", so the worktree's hunks are not provably the run's"
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    claims = peer_claims(run.root, run.run_id, path, tip, post, cache=run.claim_cache)
    if claims.unreadable or claims.deleted:
        return None, _unreadable_reason(claims)
    if claims.spans:
        post, why = _subtract_peer_spans(pre, post, claims.spans)
        if post is None:
            return None, why
    merged = apply_own_delta(pre, post, tip)
    return (merged, "") if merged is not None else (None, "a peer hunk collides with the run's")


def _rewritten_over_baseline(
    run: _Run, path: str, head_raw: Optional[bytes], entries: List[dict], worktree: bytes, peer_spans: Callable
) -> Optional[bytes]:
    """The worktree image when the journal, replayed onto the write baseline, gives it and each change over HEAD
    adds only lines the run changed since that baseline and removes only lines that baseline still held: the run wrote
    over the foreign lines, so neither one of them nor somebody else's deletion is left.

    invariant: HEAD's blob is still the run base's; a line committed since would be reverted unseen."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    sha = run.baseline.get(path)
    if head_raw is None or not sha or set(run.base_blobs.get(path, ())) != {blob_sha(head_raw)}:
        return None
    got = read_object(run.common, sha)
    pre = _image_form(run.root, path, got[1], head_raw) if got is not None and got[0] == "blob" else None
    tip = _image_form(run.root, path, head_raw, head_raw)
    if pre is None or tip is None or own_edit_journal.replay(pre, entries) != worktree:
        return None
    if peer_spans()[0] != ():
        return None
    now = worktree.splitlines(keepends=True)

    def changed(old: List[bytes], new: List[bytes]) -> list:
        codes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
        return [code[1:] for code in codes if code[0] != "equal"]

    held, base = tip.splitlines(keepends=True), pre.splitlines(keepends=True)
    own = {j for _i1, _i2, j1, j2 in changed(base, now) for j in range(j1, j2)}
    gone = {i for i1, i2, _j1, _j2 in changed(held, base) for i in range(i1, i2)}
    for i1, i2, j1, j2 in changed(held, now):
        if j1 == j2 or not own.issuperset(range(j1, j2)) or gone.intersection(range(i1, i2)):
            return None
    return worktree


def _declared_floor(run: _Run, path: str, head_raw: Optional[bytes], worktree: bytes) -> Tuple[Optional[bytes], str]:
    """A declared path's worktree image with each change wholly inside a peer's claimed span reverted to HEAD;
    ``(None, reason)`` when the worktree holds no change, a peer claim is unreadable, or a peer span cuts a change."""
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    tip = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
    post = _image_form(run.root, path, worktree, head_raw)
    if tip is None or post is None:
        return None, "an image has no LF form"
    if post == tip:
        return None, "the worktree equals HEAD"
    claims = peer_claims(run.root, run.run_id, path, tip, post, cache=run.claim_cache)
    if claims.unreadable or claims.deleted:
        return None, _unreadable_reason(claims)
    if claims.spans:
        return _subtract_peer_spans(tip, post, claims.spans)
    return post, ""


def _stage_bytes_are_chains(run: _Run, path: str, recorded: bytes) -> bool:
    """True when the path's pre-stage snapshot proves the bytes the run started from were its own chain's: the
    snapshot names the path and its bytes equal the recorded pin (LF form), or its blob is a print of the path
    by a run of this lineage (write prints or withheld prints). False when the snapshot is absent, silent on
    the path, or its bytes are nobody's in the lineage."""
    try:
        from coordinator_core.ops.dispatch_emit import run_lineage, run_write_prints, stage_dirt_snapshot
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if run.rdir is None:
            return False
        pre = stage_dirt_snapshot.pre_stage_blobs(run.rdir).get(path)
        raw = stage_dirt_snapshot.pre_stage_bytes(run.rdir, pre) if pre else None
        if raw is None:
            return False
        if raw.replace(b"\r\n", b"\n") == recorded.replace(b"\r\n", b"\n"):
            return True
        for rid in sorted(run_lineage.run_lineage_ids(run.root, run.run_id)):
            if (run_write_prints.read(run.root, rid) or {}).get(path) == pre:
                return True
            try:
                held = json.loads((record_dir(run.root, rid) / "withheld-prints.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(held, dict) and held.get(path) == pre:
                return True
        return False
    except Exception:  # noqa: BLE001 -- unproven stage bytes supersede nothing
        return False


def _whole_write_holds(entries: List[dict], worktree: bytes, tracked: bool) -> bool:
    """True when a journaled whole-file write (of a path HEAD tracks: its first entry) holds exactly ``worktree``
    (LF form). invariant: a write print hashes the whole file, so after an Edit it also covers lines others typed;
    only such a write makes a print proof of lines. A ``codex`` entry is a snapshot of the tree, not a write the run made."""
    from coordinator_core.ops.dispatch_emit.own_edit_journal import KIND_WRITE

    live = worktree.replace(b"\r\n", b"\n")
    return any(
        e.get("kind") == KIND_WRITE and e.get("agent_id") != "codex" and _lf(e.get("new", "")) == live
        for e in (entries[:1] if tracked else entries)
    )


def _worktree_is_last_print(run: _Run, path: str, worktree: bytes, recorded: bytes, tracked: bool) -> bool:
    """True when the worktree bytes are exactly the run's last recorded write print of ``path``, a journaled
    whole-file write holds them (``_whole_write_holds``) and the bytes the run staged from are proven its chain's
    (``_stage_bytes_are_chains``): the run wrote them after the recorded blob, so they supersede it."""
    try:
        from coordinator_core.ops.dispatch_emit import run_write_prints
        from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

        printed = (run_write_prints.read(run.root, run.run_id) or {}).get(path)
        return (
            bool(printed) and printed == blob_sha(worktree)
            and _whole_write_holds(run.journal.get(path, []), worktree, tracked)
            and _stage_bytes_are_chains(run, path, recorded)
        )
    except Exception:  # noqa: BLE001 -- an unreadable print supersedes nothing
        return False


def _recorded_peer_refusal(run: _Run, path: str, head_image: bytes, recorded: bytes, worktree: bytes) -> str:
    """The reason a recorded blob is refused over a peer's claim (unreadable claims, or an added block touching a peer span); '' when clear."""
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import occurrence_spans, peer_claims

    claims = peer_claims(run.root, run.run_id, path, head_image, worktree, cache=run.claim_cache)
    if claims.unreadable or claims.deleted:
        return _unreadable_reason(claims)
    if not claims.spans:
        return ""
    old_lines = head_image.splitlines(keepends=True)
    new_lines = recorded.splitlines(keepends=True)
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag not in ("insert", "replace") or j2 <= j1:
            continue
        block = b"".join(new_lines[j1:j2])
        for start, end in occurrence_spans(worktree, block):
            hit = sorted({s[2] for s in claims.spans if s[0] < end and s[1] > start})
            if hit:
                return f"peer hunk of {', '.join(hit)} overlaps the recorded blob"
    return ""


def _recorded_base_lf(run: _Run, path: str, head_raw: Optional[bytes]) -> Optional[bytes]:
    """The run's recorded base bytes of ``path`` in LF form; ``None`` when none is recorded or it has no LF form."""
    from coordinator_core.ops.dispatch_emit import recorded_base
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    raw = recorded_base.recorded_base_image(run.root, run.rdir, path)
    return _image_form(run.root, path, raw, head_raw) if raw is not None else None


def _work_entry_image(
    run: _Run, path: str, entry: Optional[bytes], post: Optional[bytes], head_raw: Optional[bytes]
) -> OwnDelta:
    """The image of a path held by a source-only result: its work-entry -> finished delta rebased onto HEAD.
    A file absent at work entry keeps the ``new-file`` source."""
    from coordinator_core.ops.dispatch_emit import recorded_base
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    def none(reason: str) -> OwnDelta:
        return OwnDelta(path, None, SOURCE_ENTRY, reason)

    try:
        worktree: Optional[bytes] = (run.root / path).read_bytes()
    except FileNotFoundError:
        worktree = None
    if worktree != post:
        return none("the worktree no longer holds the bytes the row finished with")
    if post is None:
        return none("the row deleted the path")
    post_lf = _image_form(run.root, path, post, head_raw)
    head_lf = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
    if post_lf is None or head_lf is None:
        return none("an image has no LF form")
    if entry is None:
        if head_raw is not None and head_lf != post_lf:
            return none("the row created the file, but HEAD now holds a different file there")
        return OwnDelta(path, post_lf, SOURCE_NEW_FILE)
    entry_lf = _image_form(run.root, path, entry, head_raw)
    if entry_lf is None:
        return none("the work-entry bytes have no LF form")
    image = recorded_base.rebase_onto_head(entry_lf, post_lf, head_lf)
    if image is None:
        return none("the row's delta since work entry collides with HEAD")
    return OwnDelta(path, image, SOURCE_ENTRY)


def _adopted_image(
    run: _Run, path: str, spec: dict, head_raw: Optional[bytes], worktree: bytes
) -> Tuple[Optional[bytes], str]:
    """HEAD plus the change the stage adopted, minus the spans a peer claims, plus the edits journaled since. A
    line typed after the adoption is in neither, so it is not in the image."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.own_delta_merge import apply_own_delta
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims
    from coordinator_core.ops.dispatch_emit.own_edit_journal import KIND_WRITE

    live = _image_form(run.root, path, worktree, head_raw)
    tip = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
    if live is None or tip is None:
        return None, "an image has no LF form"
    seen = spec.get("entries")
    later = run.journal.get(path, [])[seen if isinstance(seen, int) else 0:]
    writes = [i for i, e in enumerate(later) if e.get("kind") == KIND_WRITE]
    later = later[writes[-1]:] if writes else later
    image: Optional[bytes] = None
    if spec.get("blob") is not None:
        sides = []
        for sha in (spec.get("head"), spec["blob"]):
            got = read_object(run.common, sha) if sha else ("blob", b"")
            raw = got[1] if got is not None and got[0] == "blob" else None
            sides.append(_image_form(run.root, path, raw, head_raw) if raw is not None else None)
        pre, post = sides
        if pre is None or post is None:
            return None, "the adopted blob is unreadable"
        image = post if pre == tip else apply_own_delta(pre, post, tip)
        if image is None:
            return None, "a change at HEAD since the adoption collides with the adopted lines"
        claims = peer_claims(run.root, run.run_id, path, tip, image, cache=run.claim_cache)
        if claims.unreadable or claims.deleted:
            return None, _unreadable_reason(claims)
        if claims.spans:
            image, why = _subtract_peer_spans(tip, image, claims.spans)
            if image is None:
                return None, why
    if later:
        replayed, why = _journal_image(run.root, path, image, later, live)
        return _over_later_commits(run, path, head_raw, replayed, live, later) if replayed is not None else (None, why)
    return (image, "") if image is not None else (None, "the path was absent at the adoption and no edit since is journaled")


def _derive_one(run: _Run, path: str, declared: bool = False) -> OwnDelta:
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

    in_head = run.head.entry(path) is not None
    head_raw = run.head.head_bytes(path) if in_head else None
    if in_head and head_raw is None:
        return OwnDelta(path, None, SOURCE_RECORDED, "HEAD's blob is unreadable")
    from coordinator_core.contract.landing_render import GENERATED

    if path in GENERATED:
        from coordinator_core.contract import catalog_entry_split as ces

        head_image = head_raw.replace(b"\r\n", b"\n") if head_raw is not None else None
        try:
            return OwnDelta(path, ces.own_image(run.root, run.run_id, path, {}, {})["bytes"], SOURCE_RECORDED)
        except Exception as exc:  # noqa: BLE001 -- an uncuttable catalog settles to HEAD (DR-474)
            return OwnDelta(path, head_image, SOURCE_RECORDED, f"catalog not split: {exc}")
    if run.rdir is not None:
        from coordinator_core.ops.dispatch_emit.source_only_contract import entry_and_post

        # Must precede the new-file rule: the run base predates files committed before work entry.
        pair = entry_and_post(run.root, run.run_id, path)
        if pair is not None:
            return _work_entry_image(run, path, pair[0], pair[1], head_raw)
    try:
        worktree = (run.root / path).read_bytes()
    except OSError:
        worktree = None
    reasons: List[str] = []
    if worktree is not None and run.accepts(path, worktree):
        tip = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
        live = _image_form(run.root, path, worktree, head_raw)
        if tip is not None and live is not None:
            claims = peer_claims(run.root, run.run_id, path, tip, live, cache=run.claim_cache)
            if not (claims.unreadable or claims.deleted or claims.spans):
                return OwnDelta(path, live, SOURCE_RECORDED)
    if worktree is None:
        reasons.append("the worktree holds no file")
    elif path in run.adopted:
        image, why = _adopted_image(run, path, run.adopted[path], head_raw, worktree)
        return OwnDelta(path, image, SOURCE_ADOPTED, why)
    else:
        if path in run.base_absent:
            image = _image_form(run.root, path, worktree, head_raw)
            if image is not None:
                return OwnDelta(path, image, SOURCE_NEW_FILE)
            reasons.append("the new file has no LF form")
        journaled = run.journal.get(path)
        if journaled:
            wt_image = _image_form(run.root, path, worktree, head_raw)
            if wt_image is None:
                reasons.append("the worktree has no LF form")
            else:
                image, why = _journal_image(
                    run.root, path, head_raw, journaled, wt_image,
                    _peer_spans_reader(run, path, head_raw, wt_image) if declared else None,
                    base_raw=_recorded_base_lf(run, path, head_raw),
                )
                if image is not None:
                    image, why = _over_later_commits(run, path, head_raw, image, wt_image, journaled)
                if image is None:
                    spans = _peer_spans_reader(run, path, head_raw, wt_image)
                    image = _rewritten_over_baseline(run, path, head_raw, journaled, wt_image, spans)
                if image is not None:
                    return OwnDelta(path, image, SOURCE_JOURNAL)
                reasons.append(why)
        elif path in run.baseline:
            image, why = _baseline_image(run, path, run.baseline[path], head_raw, worktree)
            if image is not None:
                return OwnDelta(path, image, SOURCE_BASELINE)
            reasons.append(why)
            if declared and why.startswith(_BASELINE_EQUALS_HEAD):
                image, why = _declared_floor(run, path, head_raw, worktree)
                if image is not None:
                    return OwnDelta(path, image, SOURCE_FLOOR)
                reasons.append(why)
        elif declared:
            image, why = _declared_floor(run, path, head_raw, worktree)
            if image is not None:
                return OwnDelta(path, image, SOURCE_FLOOR)
            reasons.append(why)
        else:
            reasons.append("the path is neither new in the run, journaled, nor in its write baseline")
        recorded = run.recorded_blob(path)
        wt_image = _image_form(run.root, path, worktree, head_raw)
        head_image = _image_form(run.root, path, head_raw, head_raw) if head_raw is not None else b""
        if recorded is not None and wt_image is not None and head_image is not None:
            if _recorded_blocks_held(head_image, recorded, wt_image):
                refusal = _recorded_peer_refusal(run, path, head_image, recorded, wt_image)
                if not refusal:
                    if _worktree_is_last_print(run, path, worktree, recorded, head_raw is not None):
                        image, why = _declared_floor(run, path, head_raw, worktree)
                        if image is not None and image != head_image:
                            return OwnDelta(path, image, SOURCE_FLOOR)
                    return OwnDelta(path, recorded, SOURCE_RECORDED)
                reasons.append(refusal)
            else:
                reasons.append("the recorded blob's lines are no longer in the worktree")
    return OwnDelta(path, None, SOURCE_RECORDED, "; ".join(dict.fromkeys(r for r in reasons if r)))


def own_write_paths(root: Path, run_id: str) -> frozenset:
    """The paths the run wrote by the one notion every consumer shares (``own_writes.paths``): its own-edit
    journal, last measurement and recorded session touches. A caller names candidates for
    ``derive_own_delta`` from it. Never raises; empty when no source is readable."""
    try:
        from coordinator_core.ops.dispatch_emit import own_writes

        return own_writes.paths(Path(root), run_id)
    except Exception:  # noqa: BLE001 -- an unreadable source names no path
        return frozenset()


def derive_own_delta(
    root: Path, run_id: str, paths: Iterable[str], declared: Iterable[str] = ()
) -> Dict[str, OwnDelta]:
    """``{path: OwnDelta}`` for each named path, keyed by its repo-relative posix form.

    Only the named paths are read; a base-absent path is the run's own new file only because the caller named
    it from the run's own records. ``declared`` names the paths the run declared it writes: a journaled one keeps
    its unjournaled worktree hunks too, minus the hunks a peer claims. Never raises: a failed read is an
    ``OwnDelta`` with ``image=None``."""
    declared_set = {_norm(p) for p in declared if isinstance(p, str) and p}
    wanted = list(dict.fromkeys(_norm(p) for p in paths if isinstance(p, str) and p))
    if not wanted:
        return {}
    root = Path(root)
    try:
        run = _Run(root, run_id, wanted)
    except Exception as exc:  # noqa: BLE001 -- an unreadable HEAD or record names no own delta
        return {p: OwnDelta(p, None, SOURCE_RECORDED, f"own delta unavailable: {type(exc).__name__}: {exc}") for p in wanted}
    out: Dict[str, OwnDelta] = {}
    for path in wanted:
        try:
            out[path] = _derive_one(run, path, path in declared_set)
        except Exception as exc:  # noqa: BLE001
            out[path] = OwnDelta(path, None, SOURCE_RECORDED, f"own delta unavailable: {type(exc).__name__}: {exc}")
    return out


def declared_paths(root: Path, run_id: str) -> frozenset:
    """The run's whole declared write set, peer-held paths included (``run_write_set.run_write_set_full``), in the
    form ``derive_own_delta``'s ``declared`` takes. Never raises; empty when the record is unreadable."""
    try:
        from coordinator_core.ops.dispatch_emit import run_write_set

        ordered = run_write_set.run_write_set_full(Path(root), run_id, "", peer_held=False)[0]
        return frozenset(_norm(p) for p in ordered)
    except Exception:  # noqa: BLE001 -- an unreadable record declares nothing
        return frozenset()


def peer_trimmed_splits(root: Path, run_id: str, paths: Iterable[str], declared: Iterable[str]) -> Dict[str, Dict[str, str]]:
    """``{path: {"blob", "owner", "lines"}}`` of the derived own image (``derive_own_delta`` with ``declared``) for
    each of ``paths`` whose image differs from its LF worktree bytes, i.e. a path where a peer's hunk rides the
    worktree beside the run's own: ``blob`` is the image's sha, ``owner`` the first peer whose claim sits in the
    worktree (``unknown`` when none is named) and ``lines`` the claimed 1-based spans. A path with no image, or
    whose image is its worktree, is absent. Never raises."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object

    root = Path(root)
    out: Dict[str, Dict[str, str]] = {}
    try:
        common = resolve_git_common_dir(root)
        found: Dict[str, Tuple[bytes, bytes]] = {}
        for path, delta in derive_own_delta(root, run_id, paths, declared=declared).items():
            if delta.image is None:
                continue
            try:
                worktree = (root / path).read_bytes().replace(b"\r\n", b"\n")
            except OSError:
                continue
            if delta.image != worktree:
                found[path] = (delta.image, worktree)
        # invariant: this blob is committed as is, so a journaled path is imaged from its journal alone; the declared
        # reading keeps every unclaimed line of the worktree.
        strict = derive_own_delta(root, run_id, list(found))
        for path, (image, worktree) in found.items():
            alone = strict.get(path)
            if alone is not None and alone.source in (SOURCE_JOURNAL, SOURCE_ADOPTED) and alone.image is not None:
                image = alone.image
            if image != worktree:
                owner, lines = _claim_owner(root, run_id, path, worktree)
                out[path] = {"blob": write_object(common, b"blob", image), "owner": owner, "lines": lines}
    except Exception:  # noqa: BLE001 -- an unreadable input names no trimmed blob
        return {}
    return out


def _claim_owner(root: Path, run_id: str, path: str, worktree: bytes) -> Tuple[str, str]:
    """``(first peer run claiming a span of ``worktree``, its spans as ``a-b`` lines)``; ``("unknown", "unattributed")``
    when no claim is read."""
    unknown = ("unknown", "unattributed")
    try:
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
        from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import peer_claims

        head_raw = HeadView(root, [path]).head_bytes(path)
        tip = _image_form(root, path, head_raw, head_raw) if head_raw is not None else b""
        claims = peer_claims(root, run_id, path, tip, worktree)
        if not claims.spans:
            return unknown
        owner = claims.spans[0][2]
        return owner, ", ".join(f"{s[0] + 1}-{s[1]}" for s in claims.spans if s[2] == owner)
    except Exception:  # noqa: BLE001 -- an unreadable claim names no owner
        return unknown


def peer_trimmed_blobs(root: Path, run_id: str, paths: Iterable[str], declared: Iterable[str]) -> Dict[str, str]:
    """``{path: blob sha}`` of ``peer_trimmed_splits``. Never raises."""
    return {p: e["blob"] for p, e in peer_trimmed_splits(root, run_id, paths, declared).items()}


def own_blob(root: Path, run_id: str, path: str, declared: Optional[Iterable[str]] = None) -> Optional[str]:
    """The blob sha of ``write_object`` over the derived own image of ``path``; None when no image derives.
    ``declared`` None reads the run's declared write set (``declared_paths``)."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object

    declared = declared_paths(root, run_id) if declared is None else declared
    delta = derive_own_delta(root, run_id, [path], declared=declared).get(_norm(path))
    if delta is None or delta.image is None:
        return None
    try:
        return write_object(resolve_git_common_dir(Path(root)), b"blob", delta.image)
    except Exception:  # noqa: BLE001
        return None
