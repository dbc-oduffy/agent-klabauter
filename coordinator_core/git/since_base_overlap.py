"""In-process check that a landing drops no line a foreign commit added since the run's base.

For each landed path whose HEAD blob differs from its base blob, every HEAD line the worktree
bytes remove is attributed by position to the first-parent commit that introduced it; a line
introduced by a commit that is not the run's own is a finding. Objects are read through
``git_objects`` with no spawn; when a tree or blob cannot be read that way, one ``cat-file --batch``
per ``check`` call fetches every one the call can need. The landing commits the worktree bytes verbatim, so a landing that only inserts
lines over the run base still drops a sibling's since-base line and is a finding. A run's own commits are those whose message carries ``Checkpoint-Base:`` (or ``Checkpoint-Review-Base:``) equal to the run base; when the plan is known, those carrying
``Checkpoint-Plan:`` equal to it and either no stamped base, one on the walked chain, one among the run
base's first-parent ancestors, or one the run's own record names (``landing_integrity.closing_bases``).
A dropped line a non-own commit added is still the run's own when it matches a line the run recorded for that
path at an earlier pass that the base lacked (``kept.json``, ``withheld-prints.json``, ``measured-rev.json``, or
lines one of the run's own commits introduced): a peer hand-land swept or re-landed the run's hunk, and the
run removing it is its own edit. A standing finding
names the foreign commit and the dropped lines' range in it.
``Session-Id`` cannot discriminate (concurrent runs share it), nor can plan text alone (a prior run of the
same plan stamps it).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from coordinator_core.git.checkpoint_guard import checkpoint_plan_matches
from coordinator_core.git.commit_walk import commit_meta
from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
from coordinator_core.git.git_objects import read_object, read_ref_loose_or_packed
from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit, batch_read_objects
from coordinator_core.session import record_homes

WALK_CAP = 1000
VERSIONS_PER_PATH_CAP = 64
ANCESTOR_CAP = 256

NOTE_WALK_CAPPED = "walk-capped"
NOTE_UNREADABLE = "unreadable"

_WORD_RE = re.compile(rb"\w")
_PLAN_RE = re.compile(r"^Checkpoint-Plan: (\S.*?)\s*$", re.M)
_BASE_RE = re.compile(r"^Checkpoint-(?:Review-)?Base: ([0-9a-f]{7,40})\s*$", re.M)
_RUN_ID_RE = re.compile(r"^Checkpoint-Run-Id: (\S+)\s*$", re.M)


def is_own_commit(
    message: str,
    plan: Optional[str],
    base_sha: str,
    chain: Sequence[str] = (),
    ancestors: Sequence[str] = (),
    run_bases: Sequence[str] = (),
    run_id: Optional[str] = None,
) -> bool:
    """True when the message's checkpoint trailers name this run's plan and base.

    With ``run_id`` and an explicit ``Checkpoint-Run-Id`` trailer, that id alone decides: equal is own,
    different is foreign even when plan and base match. A message with no such trailer (or no ``run_id``)
    takes the plan/base path below.

    With ``plan`` a matching ``Checkpoint-Plan`` with no stamped base is own; a stamped base is
    accepted when it prefix-matches ``base_sha``, any sha in ``chain`` (every re-fire of a run stamps a
    new base, so the run base alone under-matches), any sha in ``ancestors`` (first-parent history below
    the run base: a re-fire stamps the base it started from, which may predate the run base) or any
    ``run_bases`` entry (the bases the run's own record names: an emitted script stamps its emit sha, which
    is off the walked chain; a same-plan checkpoint of another run stamps a different one);
    without ``plan`` only a stamped base prefix-matching ``base_sha`` (either direction) counts.
    """
    explicit = _RUN_ID_RE.findall(message)
    if run_id and explicit:
        return explicit[-1] == run_id
    stamped = _BASE_RE.findall(message)
    if plan is None:
        return any(base_sha.startswith(b) or b.startswith(base_sha) for b in stamped)
    if not any(checkpoint_plan_matches(p, plan) for p in _PLAN_RE.findall(message)):
        return False
    if not stamped:
        return True
    anchors = (base_sha, *chain, *ancestors, *run_bases)
    return any(a.startswith(b) for b in stamped for a in anchors)


def _is_plan_checkpoint(common_dir: Path, sha: str, plan: Optional[str]) -> bool:
    """True when ``sha`` is a checkpoint commit of ``plan``: its lines are a run's unlanded work, so a
    landing that rewrites one in place still drops it."""
    if plan is None:
        return False
    message = (commit_meta(common_dir, sha) or {}).get("message", "")
    return any(checkpoint_plan_matches(p, plan) for p in _PLAN_RE.findall(message))


def _halt_names_plan(message: str, plan: str, halt_plan_re: "re.Pattern[str]") -> bool:
    """True when a ``Halt-Plan`` trailer names ``plan``: a halt record of this plan under any run id."""
    return any(checkpoint_plan_matches(p, plan) for p in halt_plan_re.findall(message))


def _base_ancestors(common_dir: Path, base: str) -> List[str]:
    """First-parent shas below ``base``, newest first, bounded by ``ANCESTOR_CAP``."""
    out: List[str] = []
    meta = commit_meta(common_dir, base)
    while meta and len(out) < ANCESTOR_CAP:
        parents = meta.get("parents") or []
        if not parents:
            break
        out.append(parents[0])
        meta = commit_meta(common_dir, parents[0])
    return out


def _ask_sizing_lineage(root: Path, run_id: Optional[str]) -> Optional[str]:
    """``warp-<sizing stem>`` for an ``ask-`` run, read from its ``run.json``; None otherwise.

    A child warp run id is ``warp-<sizing stem>-<stamp>`` (``run_lineage``), so this is the lineage
    its halt records carry. One small file read, no spawn.
    """
    if not run_id or not run_id.startswith("ask-") or "/" in run_id or "\\" in run_id or ".." in run_id:
        return None
    try:
        data = json.loads((Path(record_homes.home_dir(str(root), "warp")) / run_id / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rel = data.get("sizing_rel") if isinstance(data, dict) else None
    if not isinstance(rel, str) or not rel:
        return None
    return "warp-" + Path(rel).stem


def _head_sha(worktree_root: Path) -> Optional[str]:
    gitdir = resolve_git_dir(worktree_root)
    try:
        text = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if text.startswith("ref:"):
        return read_ref_loose_or_packed(resolve_git_common_dir(worktree_root), text[4:].strip())
    return text or None


def _chain_to_base(common_dir: Path, head: str, base: str) -> Optional[Tuple[List[str], str]]:
    """First-parent shas newest -> oldest excluding base, plus base's full sha; None when base
    is not reached within the cap."""
    out: List[str] = []
    sha: Optional[str] = head
    while sha and not sha.startswith(base):
        if len(out) >= WALK_CAP:
            return None
        meta = commit_meta(common_dir, sha)
        if meta is None:
            return None
        out.append(sha)
        parents = meta.get("parents") or []
        sha = parents[0] if parents else None
    return (out, sha) if sha else None


def _lines(common_dir: Path, blob: object) -> Optional[List[bytes]]:
    if blob is ABSENT:
        return []
    if blob is None:
        return None
    obj = read_object(common_dir, blob)  # type: ignore[arg-type]
    return None if obj is None else obj[1].splitlines(keepends=True)


def _opcodes(a: List[bytes], b: List[bytes]) -> List[Tuple[str, int, int, int, int]]:
    """Full opcodes (equal included) tiling both sides. The common prefix/suffix is trimmed, so the
    quadratic matcher sees only the changed middle; a middle past ``MAX_MATCHED_MIDDLE`` is split at
    patience anchors, and a segment past the bound or the per-call difflib budget is one coarse
    ``replace`` (``run_hunk_claims.anchored_opcodes``)."""
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import MAX_DIFFLIB_LINES, anchored_opcodes

    n = min(len(a), len(b))
    lo, hi_bound = 0, n
    while lo < hi_bound:
        mid = (lo + hi_bound + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi_bound = mid - 1
    room = n - lo
    hi, hb = 0, room
    while hi < hb:
        mid = (hi + hb + 1) // 2
        if a[len(a) - mid :] == b[len(b) - mid :]:
            hi = mid
        else:
            hb = mid - 1
    ops: List[Tuple[str, int, int, int, int]] = []
    if lo:
        ops.append(("equal", 0, lo, 0, lo))
    mid_ops, _coarse = anchored_opcodes(a[lo : len(a) - hi], b[lo : len(b) - hi], line_budget=MAX_DIFFLIB_LINES)
    for tag, i1, i2, j1, j2 in mid_ops:
        ops.append((tag, i1 + lo, i2 + lo, j1 + lo, j2 + lo))
    if hi:
        ops.append(("equal", len(a) - hi, len(a), len(b) - hi, len(b)))
    return ops


_TOKEN_RE = re.compile(rb"[A-Za-z_]\w{3,}")
_STOP_TOKENS = frozenset({b"assert", b"return", b"self", b"True", b"False", b"None", b"else", b"import", b"from"})
STRONGER_REWRITE_GAP = 2


def _tokens(line: bytes) -> set:
    return {t for t in _TOKEN_RE.findall(line) if t not in _STOP_TOKENS}


def _stronger_rewrites(
    ops: Sequence[Tuple[str, int, int, int, int]],
    head_lines: List[bytes],
    new_lines: List[bytes],
    base_texts: set,
) -> set:
    """HEAD indices of removed lines the landing rewrites rather than drops: a net-new line (not base text,
    so a restore of base content never qualifies) in the same hunk or within ``STRONGER_REWRITE_GAP`` equal
    lines of it shares an identifier with the removed line, each new line excusing one. A reorder that
    deletes a line and adds a rewritten one two lines on is a rewrite; a bare delete, a revert to base
    text, and an unrelated nearby insert stay drops. Shared identifiers are the only test: whether the
    new line is stronger than the removed one is not checked, so a weakening that keeps an identifier is
    excused too."""
    net_new = {
        j
        for tag, _i1, _i2, j1, j2 in ops
        if tag in ("insert", "replace")
        for j in range(j1, j2)
        if new_lines[j].rstrip(b"\r\n") not in base_texts and _WORD_RE.search(new_lines[j])
    }
    if not net_new:
        return set()
    used: set = set()
    excused: set = set()
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag not in ("delete", "replace"):
            continue
        near = {j for j in range(j1, j2) if j in net_new}
        for step in (-1, 1):
            gap, m = 0, n + step
            while 0 <= m < len(ops) and gap <= STRONGER_REWRITE_GAP:
                t, a1, a2, b1, b2 = ops[m]
                if t == "equal":
                    gap += a2 - a1
                else:
                    near.update(j for j in range(b1, b2) if j in net_new)
                m += step
        for i in range(i1, i2):
            toks = _tokens(head_lines[i])
            for j in sorted(near - used):
                if toks & _tokens(new_lines[j]):
                    used.add(j)
                    excused.add(i)
                    break
    return excused


_BLOB_ID_RE = re.compile(r"[0-9a-f]{40}")
_RECORD_FILES = ("kept.json", "withheld-prints.json", "measured-rev.json")


def _recorded_blob_ids(node: object, path: str, out: set) -> None:
    """Blob ids a run record maps to ``path``: a ``{path: blob}`` map at any depth under the record
    (kept.json nests it as ``chunks.<id>.paths``; measured-rev.json as ``blobs``)."""
    if isinstance(node, dict):
        hit = node.get(path)
        if isinstance(hit, str) and _BLOB_ID_RE.fullmatch(hit):
            out.add(hit)
        for value in node.values():
            if isinstance(value, (dict, list)):
                _recorded_blob_ids(value, path, out)
    elif isinstance(node, list):
        for value in node:
            if isinstance(value, (dict, list)):
                _recorded_blob_ids(value, path, out)


def _recorded_ids_of_run(root: Path, run_id: Optional[str], path: str) -> List[str]:
    """Blob ids the run's records map to ``path``; empty without a safe run id or record."""
    if not run_id:
        return []
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        directory = record_dir(root, run_id)
    except ValueError:
        return []
    ids: set = set()
    for name in _RECORD_FILES:
        try:
            _recorded_blob_ids(json.loads((directory / name).read_text(encoding="utf-8")), path, ids)
        except (OSError, ValueError):
            continue
    return sorted(ids)


class _Objects:
    """One ``check`` call's object reads: in process first, then at most one ``cat-file --batch``.

    The first unreadable tree or blob fetches everything the call can still ask for, so a later miss
    never spawns again. What git cannot name either stays None, never ``ABSENT``.
    """

    def __init__(
        self, root: Path, common_dir: Path, paths: Sequence[str], head: str, base: str, run_id: Optional[str]
    ) -> None:
        self.root, self.common_dir, self.paths = root, common_dir, list(paths)
        self.head, self.base, self.run_id = head, base, run_id
        self._at: Optional[Dict[str, str]] = None
        self._payloads: Dict[str, bytes] = {}

    def blob(self, sha: str, path: str) -> object:
        found = _blob_at_commit(self.common_dir, sha, path)
        if found is not None:
            return found
        name = f"{sha}:{path}"
        return self._fetched(name).get(name)

    def lines(self, blob: object) -> Optional[List[bytes]]:
        found = _lines(self.common_dir, blob)
        if found is not None or not isinstance(blob, str):
            return found
        self._fetched(blob)
        payload = self._payloads.get(blob)
        return None if payload is None else payload.splitlines(keepends=True)

    def _fetched(self, trigger: str) -> Dict[str, str]:
        """``{<commit>:<path>: blob oid}`` from the one fetch, spawning it on first use."""
        if self._at is not None:
            return self._at
        walked = _chain_to_base(self.common_dir, self.head, self.base)
        chain = walked[0] if walked else []
        full_base = walked[1] if walked else self.base
        names = [trigger]
        oids: set = set()
        for path in self.paths:
            for sha in dict.fromkeys((self.head, self.base, full_base, *chain)):
                found = _blob_at_commit(self.common_dir, sha, path)
                if found is None:
                    names.append(f"{sha}:{path}")
                elif found is not ABSENT:
                    oids.add(found)
            oids.update(_recorded_ids_of_run(self.root, self.run_id, path))
        names.extend(o for o in sorted(oids) if read_object(self.common_dir, o) is None)
        self._at = {}
        for name, (oid, kind, payload) in batch_read_objects(self.common_dir, names).items():
            if kind != "blob":
                continue
            self._payloads[oid] = payload
            if ":" in name:
                self._at[name] = oid
        return self._at


def _own_recorded_lines(
    root: Path,
    common_dir: Path,
    run_id: Optional[str],
    path: str,
    base_blob: object,
    read: Optional[Callable[[object], Optional[List[bytes]]]] = None,
) -> Counter:
    """Lines this run itself recorded for ``path`` at an earlier pass (kept.json, withheld-prints.json,
    measured-rev.json blobs), minus the lines the base already held, as a multiset keyed on the
    newline-stripped text. A peer commit that swept the run's in-flight hunks adds lines in this set;
    removing them is the run's own edit, not a foreign drop. Empty without a safe run id or record."""
    read = read or (lambda blob: _lines(common_dir, blob))
    own: Counter = Counter()
    for blob in _recorded_ids_of_run(root, run_id, path):
        lines = read(blob)
        if lines:
            own |= Counter(l.rstrip(b"\r\n") for l in lines)
    base_lines = read(base_blob) or []
    own.subtract(Counter(l.rstrip(b"\r\n") for l in base_lines))
    return +own


def _own_commit_lines(
    common_dir: Path,
    versions: Sequence[Tuple[str, object]],
    own: set,
    base_blob: object,
    read: Optional[Callable[[object], Optional[List[bytes]]]] = None,
) -> Counter:
    """Lines each run-own commit in ``versions`` (newest first) introduced to the path over the version
    below it, minus the lines the base held, as a multiset keyed on the newline-stripped text. A peer
    re-landing the run's byte-identical lines after the run's own commit dropped them adds lines in this set;
    a line an own commit merely carried over from a peer commit is not here. Unreadable blobs add nothing."""
    read = read or (lambda b: _lines(common_dir, b))
    out: Counter = Counter()
    for k, (sha, blob) in enumerate(versions):
        if sha not in own:
            continue
        older_blob = versions[k + 1][1] if k + 1 < len(versions) else base_blob
        lines, older = read(blob), read(older_blob)
        if lines is None or older is None:
            continue
        added = Counter(l.rstrip(b"\r\n") for l in lines)
        added.subtract(Counter(l.rstrip(b"\r\n") for l in older))
        out |= +added
    base_lines = read(base_blob) or []
    out.subtract(Counter(l.rstrip(b"\r\n") for l in base_lines))
    return +out


def check(
    worktree_root: Path,
    paths: Sequence[str],
    base_sha: str,
    *,
    run_id: Optional[str] = None,
    plan: Optional[str] = None,
    head: Optional[str] = None,
) -> Tuple[list, List[str]]:
    """Return ``(findings, notes)``. Findings are ``landing_integrity.Finding`` with reason
    ``SINCE_BASE_OVERLAP``; notes carry finding-free markers (``walk-capped``, ``unreadable:<path>``)
    the caller surfaces. ``run_id`` is accepted for the pinned signature; a commit whose subject
    ``ask_contract.halted_run_id`` or ``halted_code_run_id`` (the halt lane's code-write commit) parses to ``run_id`` or to a run id of the same sizing lineage
    (``ask_contract.run_lineage``: a refire's predecessor; for an ``ask-`` run, caller or halted, the
    lineage of the sizing its ``state/warp/<run_id>/run.json`` names, so a child warp run's halt record
    and a parent ask's halt record are each own), or whose
    ``Halt-Plan`` trailer names ``plan`` (an earlier run id of the same plan), is the caller's own halt
    record. ``plan`` narrows the own-commit test to this run's plan."""
    from coordinator_core.ops.dispatch_emit.landing_integrity import SINCE_BASE_OVERLAP, Finding

    root = Path(worktree_root)
    common_dir = resolve_git_common_dir(root)
    head = head or _head_sha(root)
    findings: list = []
    notes: List[str] = []
    if not head or not base_sha:
        return findings, notes
    # The first-parent chain is read only once a path has a removed line to attribute; a landing
    # that drops nothing never pays the commit walk.
    newest_first: List[str] = []
    oldest_first: List[str] = []
    chain_walked = False
    if len(base_sha) != 40:
        walked = _chain_to_base(common_dir, head, base_sha)
        if walked is None:
            notes.append(NOTE_WALK_CAPPED)
            return findings, notes
        newest_first, base_sha = walked
        oldest_first = list(reversed(newest_first))
        chain_walked = True
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        HALT_PLAN_TRAILER, halted_code_run_id, halted_run_id, run_lineage,
    )

    lineage = run_lineage(run_id) or _ask_sizing_lineage(root, run_id)
    halt_plan_re = re.compile(r"^" + re.escape(HALT_PLAN_TRAILER) + r":[ \t]*(\S+)[ \t]*$", re.M)
    own_cache: List[set] = []
    halted_lineages: Dict[str, Optional[str]] = {}

    def halted_lineage(halted: str) -> Optional[str]:
        """Sizing lineage of a halted run id: a warp run's own, or an ``ask-`` run's via its run.json."""
        if halted not in halted_lineages:
            halted_lineages[halted] = run_lineage(halted) or _ask_sizing_lineage(root, halted)
        return halted_lineages[halted]

    def own_commits() -> set:
        """The run's own commits, computed once on the first path that reaches the version walk."""
        if own_cache:
            return own_cache[0]
        run_bases: Tuple[str, ...] = ()
        if run_id and plan is not None:
            from coordinator_core.ops.dispatch_emit.landing_integrity import closing_bases

            run_bases = tuple(closing_bases(root, run_id, {}))
        own = set()
        ancestors: Optional[List[str]] = None
        for sha in newest_first:
            message = (commit_meta(common_dir, sha) or {}).get("message", "")
            is_own = is_own_commit(message, plan, base_sha, newest_first, (), run_bases, run_id)
            if not is_own and plan is not None and _BASE_RE.search(message) and not (run_id and _RUN_ID_RE.search(message)):
                if ancestors is None:
                    ancestors = _base_ancestors(common_dir, base_sha)
                is_own = is_own_commit(message, plan, base_sha, newest_first, ancestors, run_bases, run_id)
            subject = message.split("\n", 1)[0]
            halted = halted_run_id(subject) or halted_code_run_id(subject)
            if (
                is_own
                or (run_id is not None and halted == run_id)
                or (lineage is not None and halted is not None and halted_lineage(halted) == lineage)
                or (plan is not None and _halt_names_plan(message, plan, halt_plan_re))
            ):
                own.add(sha)
        own_cache.append(own)
        return own

    objects = _Objects(root, common_dir, paths, head, base_sha, run_id)
    for path in paths:
        try:
            raw = (root / path).read_bytes()
        except OSError:
            notes.append(f"{NOTE_UNREADABLE}:{path}")
            continue
        head_blob = objects.blob(head, path)
        base_blob = objects.blob(base_sha, path)
        if head_blob == base_blob or head_blob is None or head_blob is ABSENT:
            continue
        head_lines = objects.lines(head_blob)
        # Trap: under core.autocrlf the worktree holds CRLF while blobs hold LF, so a raw
        # line compare reads every line as dropped. Compare in the blob's line-ending form.
        if head_lines is not None and b"\r\n" in raw and not any(l.endswith(b"\r\n") for l in head_lines):
            raw = raw.replace(b"\r\n", b"\n")
        new_lines = raw.splitlines(keepends=True)
        if head_lines is None or head_lines == new_lines:
            if head_lines is None:
                notes.append(f"{NOTE_UNREADABLE}:{path}")
            continue
        # A replace that is no shorter than the span it overwrites rewrites or extends those lines in
        # place (a modification); only a pure delete or a replace's surplus head lines are dropped.
        head_ops = _opcodes(head_lines, new_lines)
        # A removed head line the landing re-inserts elsewhere (a move) is not a drop: each
        # inserted line with a word character cancels one removed line of equal text.
        inserted = Counter(
            l.rstrip(b"\r\n") for tag, _i1, _i2, j1, j2 in head_ops if tag in ("insert", "replace") for l in new_lines[j1:j2]
        )
        # A line rewritten in place stays tracked (soft) only to catch one a foreign plan checkpoint added.
        tracked: List[Tuple[int, bool]] = []
        excused: set = set()
        if any(op[0] in ("delete", "replace") for op in head_ops):
            base_lines = objects.lines(base_blob) or []
            excused = _stronger_rewrites(
                head_ops, head_lines, new_lines, {l.rstrip(b"\r\n") for l in base_lines}
            )
        for tag, i1, i2, j1, j2 in head_ops:
            if tag not in ("delete", "replace"):
                continue
            rewritten_to = i1 + (j2 - j1) if tag == "replace" else i1
            for i in range(i1, i2):
                if i in excused:
                    continue
                text = head_lines[i].rstrip(b"\r\n")
                if inserted[text] > 0 and _WORD_RE.search(text):
                    inserted[text] -= 1
                else:
                    tracked.append((i, i < rewritten_to))
        if not tracked:
            continue
        if not chain_walked:
            walked = _chain_to_base(common_dir, head, base_sha)
            if walked is None:
                notes.append(NOTE_WALK_CAPPED)
                return findings, notes
            newest_first, base_sha = walked
            oldest_first = list(reversed(newest_first))
            chain_walked = True
        versions: List[Tuple[str, object]] = []
        prev: object = base_blob
        for sha in oldest_first:
            blob = objects.blob(sha, path)
            if blob is None or blob == prev:
                continue
            versions.append((sha, blob))
            prev = blob
        versions.reverse()
        if len(versions) > VERSIONS_PER_PATH_CAP:
            notes.append(NOTE_WALK_CAPPED)
            continue
        own = own_commits()
        removed_by: Dict[str, int] = {}
        origin: Dict[str, Tuple[int, int]] = {}
        own_lines: Optional[Counter] = None
        cur = head_lines
        unreadable = False
        for k, (sha, _blob) in enumerate(versions):
            older_blob = versions[k + 1][1] if k + 1 < len(versions) else base_blob
            older = objects.lines(older_blob)
            if older is None:
                unreadable = True
                break
            still: List[Tuple[int, bool]] = []
            hits: List[int] = []
            ops = _opcodes(older, cur)
            for i, soft in tracked:
                for tag, i1, _i2, j1, j2 in ops:
                    if j1 <= i < j2:
                        if tag == "equal":
                            still.append((i1 + (i - j1), soft))
                        elif sha not in own and not (soft and not _is_plan_checkpoint(common_dir, sha, plan)):
                            hits.append(i)
                        break
            if hits:
                if own_lines is None:
                    own_lines = _own_recorded_lines(root, common_dir, run_id, path, base_blob, objects.lines)
                    own_lines |= _own_commit_lines(common_dir, versions, own, base_blob, objects.lines)
                foreign = []
                for i in hits:
                    text = cur[i].rstrip(b"\r\n")
                    if own_lines[text] > 0 and _WORD_RE.search(text):
                        own_lines[text] -= 1
                    else:
                        foreign.append(i)
                if foreign:
                    removed_by[sha] = len(foreign)
                    origin[sha] = (min(foreign) + 1, max(foreign) + 1)
            tracked, cur = still, older
            if not tracked or removed_by:
                break
        if unreadable:
            notes.append(f"{NOTE_UNREADABLE}:{path}")
        for sha, n in removed_by.items():
            lo, hi = origin[sha]
            findings.append(
                Finding(
                    path,
                    SINCE_BASE_OVERLAP,
                    f"drops {n} line(s) added by {sha[:10]} since base {base_sha[:10]} "
                    f"(origin: {path} lines {lo}-{hi} of {sha[:10]}, not in this run's recorded hunks)",
                )
            )
    return findings, notes


def find_overlaps(
    worktree_root: Path,
    paths: Sequence[str],
    base_sha: str,
    *,
    run_id: Optional[str] = None,
    plan: Optional[str] = None,
) -> list:
    """The ``landing_integrity.since_base_findings`` contract: findings only, no notes."""
    return check(worktree_root, paths, base_sha, run_id=run_id, plan=plan)[0]
