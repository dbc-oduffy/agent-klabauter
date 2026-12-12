"""A run's own image of a path, derived at use from its journaled writes plus the live tree.

``derive_own_delta`` answers "what bytes are this run's own change to this path now" for the paths a caller
names from the run's own records. Rules, first match decides: (1) a path absent from the run's base tree
(its record dir's base sha, resumed chain included) and present in the worktree is a new file whose whole LF
worktree image is the run's own, whichever leg wrote it; (1b) for a path the caller also names in ``declared``,
the earliest chain base's bytes diffed to the worktree and merged onto HEAD, less the hunks that were dirty
when the chain's first stage began (``foreign_at_baseline``) and the hunks a peer claims, whichever leg wrote
it; (2) journaled edits replay onto HEAD, the worktree's
bytes winning for the blocks those edits touched (and for the whole file when the journal opens with a
whole-file write); (3) the write baseline's pre->post merge onto HEAD; (4) the recorded
``withheld-own-delta.json`` blob, only while its added lines are still in the worktree. Rules (1b), (3) and (4)
first subtract the hunks other live or paused runs claim (``own_delta_peer_claims``) and refuse when a peer's
claim is unreadable or overlaps the run's own hunk.

Invariants: a path the caller does not name is never read; the tree is never scanned for untracked files, so a
peer's new file stays out; one batched HEAD read per call and no process spawn; never raises, every failure is
an ``OwnDelta`` with ``image=None`` and a ``reason``.
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

SOURCE_NEW_FILE = "new-file"
SOURCE_JOURNAL = "journal"
SOURCE_BASELINE = "baseline"
SOURCE_RECORDED = "recorded"
SOURCE_BASE_DIFF = "base-diff"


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

    def __init__(self, root: Path, run_id: str, paths: List[str], declared: frozenset = frozenset()) -> None:
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, own_edit_journal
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
        self.declared = declared
        self.chain: List[Tuple[str, str]] = []
        self.bases = self._chain_bases()
        self.base_absent = self._base_absent(paths)
        self._recorded: Optional[Dict[str, str]] = None
        self.claim_cache: dict = {}

    def _chain_bases(self) -> List[str]:
        """The distinct base shas of the run chain, nearest run first; ``self.chain`` keeps every resolved ``(run id, base)``
        pair, so ``chain[-1]`` is the earliest attempt."""
        from coordinator_core.ops.dispatch_emit import land_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        ids = land_run._chain_run_ids(self.root, self.run_id) or [self.run_id]
        bases: List[str] = []
        for rid in ids:
            try:
                base = land_run._chain_run_base(record_dir(self.root, rid))
            except ValueError:
                continue
            if base is None:
                continue
            self.chain.append((rid, base))
            if base not in bases:
                bases.append(base)
        return bases

    def _base_absent(self, paths: List[str]) -> set:
        """The ``paths`` present in none of the chain's base trees; empty when no base resolves or one is unreadable."""
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        bases = self.bases
        if not bases:
            return set()
        present: set = set()
        for base in bases:
            found = landing_halted_view.tree_entries(self.root, base, paths)
            if found is None:
                return set()
            present.update(found)
        return {p for p in paths if p not in present}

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


def _worktree_wins_in_blocks(journal_image: bytes, worktree: bytes, entries: List[dict]) -> bytes:
    """``journal_image`` with the worktree's lines swapped in wherever they differ inside a journaled block."""
    if journal_image == worktree:
        return journal_image
    spans = _block_spans(journal_image, entries)
    old_lines = journal_image.splitlines(keepends=True)
    new_lines = worktree.splitlines(keepends=True)
    out: List[bytes] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            out.extend(old_lines[i1:i2])
        elif any((i1 < end and i2 > start) or (i1 == i2 and start <= i1 <= end) for start, end in spans):
            out.extend(new_lines[j1:j2])
        else:
            out.extend(old_lines[i1:i2])
    return b"".join(out)


def _journal_image(
    root: Path, path: str, head_raw: Optional[bytes], entries: List[dict], worktree: bytes
) -> Tuple[Optional[bytes], str]:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    used = list(entries)
    image = own_edit_journal.replay(head_raw, used, root=root, path=path)
    if image is None:
        used = [e for e in entries if _held(e, worktree)]
        image = own_edit_journal.replay(head_raw, used, root=root, path=path)
        if image is None:
            return None, "the journaled edits do not replay onto HEAD"
    if used and used[0].get("kind") == own_edit_journal.KIND_WRITE:
        # invariant: a whole-file write makes every line one journaled block, so the worktree would win everywhere and
        # carry a peer's later hunks in the shared file; the replayed journal is the run's own image.
        return image, ""
    return _worktree_wins_in_blocks(image, worktree, used), ""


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
        return None, "the baseline equals HEAD, so the worktree's hunks are not provably the run's"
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


def _foreign_at_chain_start(run: _Run, rid: str, path: str, head_raw: Optional[bytes]) -> Tuple[Optional[bytes], str]:
    """``(LF image of the path as it was dirty when the chain's first stage began, "")``; ``(None, "")`` when the
    path was clean then; ``(None, reason)`` when that stage's record cannot say."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    try:
        doc = json.loads((record_dir(run.root, rid) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "the chain's first stage record is unreadable"
    if not isinstance(doc, dict):
        return None, "the chain's first stage record is unreadable"
    marker = doc.get("foreign_at_baseline")
    sha = marker.get(path) if isinstance(marker, dict) else None
    if sha is None:
        return None, ""
    got = read_object(run.common, sha) if isinstance(sha, str) else None
    image = _image_form(run.root, path, got[1], head_raw) if got is not None and got[0] == "blob" else None
    if image is None:
        return None, "the dirt the path carried when the chain began is unreadable"
    return image, ""


def _base_diff_image(run: _Run, path: str, head_raw: Optional[bytes], worktree: bytes) -> Tuple[Optional[bytes], str]:
    """HEAD's LF bytes plus the change from the earliest chain base to the worktree, less the hunks that were dirty
    when the chain began and the hunks a peer claims; ``(None, reason)`` when no such image is provable."""
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.own_delta_merge import apply_own_delta
    from coordinator_core.ops.dispatch_emit import landing_halted_view
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form
    from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import _added_blocks, occurrence_spans, peer_claims

    if not run.chain:
        return None, "no run base resolves"
    if head_raw is None:
        return None, "the path is absent from HEAD"
    rid, base = run.chain[-1]
    found = landing_halted_view.tree_entries(run.root, base, [path])
    entry = found.get(path) if found is not None else None
    if entry is None:
        return None, "the run base tree is unreadable or lacks the path"
    got = read_object(run.common, entry[1])
    if got is None or got[0] != "blob":
        return None, "the run base blob is unreadable"
    pre, post, tip = (_image_form(run.root, path, raw, head_raw) for raw in (got[1], worktree, head_raw))
    if pre is None or post is None or tip is None:
        return None, "an image has no LF form"
    if pre == post:
        return None, "the worktree equals the run base"
    claims = peer_claims(run.root, run.run_id, path, tip, post, cache=run.claim_cache)
    if claims.unreadable or claims.deleted:
        return None, _unreadable_reason(claims)
    spans = list(claims.spans)
    foreign, why = _foreign_at_chain_start(run, rid, path, head_raw)
    if why:
        return None, why
    if foreign is not None:
        for block in _added_blocks(pre, foreign):
            spans.extend((start, end, "the chain-start dirt") for start, end in occurrence_spans(post, block))
    if spans:
        post, why = _subtract_peer_spans(pre, post, spans)
        if post is None:
            return None, why
        if post == pre:
            return None, "the worktree's changes over the run base are all peer or chain-start hunks"
    merged = apply_own_delta(pre, post, tip)
    return (merged, "") if merged is not None else (None, "a peer hunk collides with the run's")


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


def _derive_one(run: _Run, path: str) -> OwnDelta:
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    in_head = run.head.entry(path) is not None
    head_raw = run.head.head_bytes(path) if in_head else None
    if in_head and head_raw is None:
        return OwnDelta(path, None, SOURCE_RECORDED, "HEAD's blob is unreadable")
    try:
        worktree = (run.root / path).read_bytes()
    except OSError:
        worktree = None
    reasons: List[str] = []
    if worktree is None:
        reasons.append("the worktree holds no file")
    else:
        if path in run.base_absent:
            image = _image_form(run.root, path, worktree, head_raw)
            if image is not None:
                return OwnDelta(path, image, SOURCE_NEW_FILE)
            reasons.append("the new file has no LF form")
        if path in run.declared:
            image, why = _base_diff_image(run, path, head_raw, worktree)
            if image is not None:
                return OwnDelta(path, image, SOURCE_BASE_DIFF)
            reasons.append(why)
        journaled = run.journal.get(path)
        if journaled:
            wt_image = _image_form(run.root, path, worktree, head_raw)
            if wt_image is None:
                reasons.append("the worktree has no LF form")
            else:
                image, why = _journal_image(run.root, path, head_raw, journaled, wt_image)
                if image is not None:
                    return OwnDelta(path, image, SOURCE_JOURNAL)
                reasons.append(why)
        elif path in run.baseline:
            image, why = _baseline_image(run, path, run.baseline[path], head_raw, worktree)
            if image is not None:
                return OwnDelta(path, image, SOURCE_BASELINE)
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
                    return OwnDelta(path, recorded, SOURCE_RECORDED)
                reasons.append(refusal)
            else:
                reasons.append("the recorded blob's lines are no longer in the worktree")
    return OwnDelta(path, None, SOURCE_RECORDED, "; ".join(dict.fromkeys(r for r in reasons if r)))


def derive_own_delta(root: Path, run_id: str, paths: Iterable[str], declared: Iterable[str] = ()) -> Dict[str, OwnDelta]:
    """``{path: OwnDelta}`` for each named path, keyed by its repo-relative posix form.

    Only the named paths are read; a base-absent path is the run's own new file only because the caller named
    it from the run's own records. ``declared`` names the paths the run declared it writes: only those get the
    ``base-diff`` rule. Never raises: a failed read is an ``OwnDelta`` with ``image=None``."""
    wanted = list(dict.fromkeys(_norm(p) for p in paths if isinstance(p, str) and p))
    if not wanted:
        return {}
    root = Path(root)
    declared_set = frozenset(_norm(p) for p in declared if isinstance(p, str) and p)
    try:
        run = _Run(root, run_id, wanted, declared_set)
    except Exception as exc:  # noqa: BLE001 -- an unreadable HEAD or record names no own delta
        return {p: OwnDelta(p, None, SOURCE_RECORDED, f"own delta unavailable: {type(exc).__name__}: {exc}") for p in wanted}
    out: Dict[str, OwnDelta] = {}
    for path in wanted:
        try:
            out[path] = _derive_one(run, path)
        except Exception as exc:  # noqa: BLE001
            out[path] = OwnDelta(path, None, SOURCE_RECORDED, f"own delta unavailable: {type(exc).__name__}: {exc}")
    return out


def own_blob(root: Path, run_id: str, path: str) -> Optional[str]:
    """The blob sha of ``write_object`` over the derived own image of ``path``; None when no image derives."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object

    delta = derive_own_delta(root, run_id, [path]).get(_norm(path))
    if delta is None or delta.image is None:
        return None
    try:
        return write_object(resolve_git_common_dir(Path(root)), b"blob", delta.image)
    except Exception:  # noqa: BLE001
        return None
