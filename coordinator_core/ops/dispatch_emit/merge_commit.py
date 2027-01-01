"""``dispatch.commit_merge``: commits an already-resolved two-parent merge without touching unrelated shared-index state.

Params: ``{theirs_ref, resolved_dir, conflicted: [repo-relative path], message, expected_head, merge_base?}``.
``merge_base`` (a commit) overrides git's computed base: re-doing a merge whose earlier commit already
lists ``theirs`` as a parent (an "ours" carry that dropped its files) has ``theirs`` as the computed
base, so without the override git finds nothing to merge.
The merge tree is computed by ``merge-tree --write-tree`` and completed in a private index with the
bytes found under ``resolved_dir`` for each conflicted path; the commit has parents ``[HEAD, theirs]``.
The shared index and worktree are synced to the new commit BEFORE ``update-ref`` moves HEAD (a CAS on
``expected_head``), so a sync failure leaves HEAD where it was and the synced paths restored.
A path theirs changed whose worktree differs from HEAD is folded: ``sync_landed_paths`` 3-way merges
ours=worktree, base=old HEAD, theirs=new commit into the worktree before ``update-ref``, then the
index entry moves to the new commit. A path that cannot be folded, or whose index entry already
differs from HEAD, refuses ``dirty-target`` with no index or worktree change.
Run records are the exception (``run_record_merge.resolve_set``: cross-box records and the plan a winning
halt names). A conflict set larger than ``conflicted`` by resolvable records alone is resolved by the engine.
A dirty ``halted.json``, and any staged or unfoldable record, is resolved from its worktree bytes against
the new commit's bytes, written to worktree and index, and listed in ``synced.folded``. A staged record
whose index differs from its worktree still refuses ``dirty-target``.
A dirty plan that cannot be folded, and that the engine settled in this merge or a halt record committed in the
new commit names, keeps the worktree hunks that overlap no landed hunk (unstaged) and takes the landed text
where they overlap; its whole worktree bytes are the losing blob. Any other dirty plan refuses ``dirty-target``.
A losing blob of worktree bytes is referenced by no commit, so ``git gc`` prunes it once it ages out.
Reply (ok): ``{ok, commit, parents, synced: {checked_out, removed, folded}}``, plus
``run_records_resolved: [{path, losing_blob}]`` when the engine resolved any path.
Reply (refused): ``{ok: false, refused, detail, reason, next}`` (``reason`` and ``next`` are the printed
text), ``refused`` one of ``bad-params``, ``head-moved``,
``conflict-set-changed`` (detail ``{new, gone}``), ``resolved-missing``, ``conflict-marker``,
``dirty-target`` (detail ``{unfoldable, staged, hunks}``; ``hunks[path]`` lists ``{base_lines, run, head}``
for a path whose worktree edit collides with theirs, empty for other unfoldable paths), ``unexpected-staged``, ``sync-failed``; HEAD never
moves on a refusal and the folded worktree bytes are restored; a folded path a peer edited since is
left as is and the refusal ``detail`` becomes ``{cause, restore_skipped}`` (``dirty-target`` instead adds
``restore_skipped`` to its own ``detail``).
The git spawn count is a per-call constant (path lists are chunked at 200), not a function of path count.
No test step, no hooks: the reflog line is written explicitly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from coordinator_core.git.run import GitResult, run_git
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops import refusal_brief

OP_NAME = "dispatch.commit_merge"

_CHUNK = 200
_MARKER = re.compile(rb"(?m)^(?:<<<<<<<|>>>>>>>) ")
_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
# invariant: reason plus next, in bytes, that the CLI's printed brief holds without cutting either
_BRIEF_ROOM = 264

_NEXT_PARAMS = "pass theirs_ref, resolved_dir, conflicted, message and a full-sha expected_head"
_NEXT_MERGE_BASE = "pass merge_base as a commit ref, or omit it"
_NEXT_RESOLVED_DIR = "pass a resolved_dir inside the repo"
_NEXT_REFS = "fetch, then pass theirs_ref and merge_base that name existing commits"
_NEXT_MERGE_TREE = "pass a theirs_ref or merge_base that git merge-tree can merge with HEAD"
_NEXT_HEAD = "redo the resolution on the new HEAD and pass it as expected_head"
_NEXT_CONFLICTS = "resolve any new paths and pass the current conflict set as conflicted"
_NEXT_MISSING = "write each resolved file under resolved_dir, then re-run"
_NEXT_MARKER = "remove the conflict markers from the resolved files, then re-run"
_NEXT_UNFOLDABLE = "let the edits' owner commit them, then re-run on the new HEAD"
_NEXT_STAGED = "let whoever staged them commit, then re-run on the new HEAD"
_NEXT_UNEXPECTED = "let whoever staged them commit or unstage, then re-run"
_NEXT_SYNC = "fix the git fault named here (lock or permissions), then re-run"
_NEXT_CAS = "if HEAD moved, redo the resolution on it; else clear the ref fault named here"


def has_conflict_marker(data: bytes) -> bool:
    """True when ``data`` has a line starting ``<<<<<<< `` or ``>>>>>>> ``. A bare ``=======`` rule is not a marker. Pure."""
    return _MARKER.search(data) is not None


def _chunks(items: list) -> Iterable[list]:
    for i in range(0, len(items), _CHUNK):
        yield items[i : i + _CHUNK]


def _cost(text: str) -> int:
    return refusal_brief.size(text) - 2


def _listed(paths: list, room: int) -> str:
    """``paths`` comma-joined within ``room`` bytes; when they do not all fit, the leading ones and the total count."""
    full = ", ".join(paths)
    if _cost(full) <= room:
        return full
    shown: list = []
    for path in paths:
        if _cost(f"{', '.join([*shown, path])} ({len(shown) + 1} of {len(paths)} shown)") > room:
            break
        shown.append(path)
    return f"{', '.join(shown)} ({len(shown)} of {len(paths)} shown)" if shown else f"{len(paths)} path(s), see record"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _room(next_action: str) -> int:
    return _BRIEF_ROOM - _cost(next_action)


def _named(prefix: str, paths: list, next_action: str) -> str:
    return prefix + _listed(paths, _room(next_action) - _cost(prefix))


def _refuse(code: str, detail, reason: str, next_action: str) -> dict:
    """A refusal: ``detail`` is the structured fact, ``reason`` and ``next`` the printed text.

    ``next_action`` holds no ``". "``: the printer cuts it there.
    """
    return {"ok": False, "refused": code, "detail": detail, "reason": _one_line(reason), "next": next_action}


def _refuse_dirty(detail: dict, skipped: Optional[list] = None) -> dict:
    if detail["staged"]:
        paths, prefix, nxt = detail["staged"], "staged changes block the merge: ", _NEXT_STAGED
    else:
        paths, prefix, nxt = detail["unfoldable"], "cannot merge worktree edits: ", _NEXT_UNFOLDABLE
    out = _refuse("dirty-target", detail, _named(prefix, paths, nxt), nxt)
    if skipped:
        out["detail"] = {**detail, "restore_skipped": skipped}
        out["reason"] = _one_line(_with_skipped(prefix, paths, skipped, nxt))
    return out


def _with_skipped(prefix: str, paths: list, skipped: list, next_action: str) -> str:
    note_prefix = "; not restored: "
    room = _room(next_action) - _cost(prefix) - _cost(note_prefix)
    note = note_prefix + _listed(skipped, room // 2)
    return prefix + _listed(paths, _room(next_action) - _cost(prefix) - _cost(note)) + note


def _nul_split(raw: bytes) -> list:
    return [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]


class _Repo:
    """The shared worktree; every call runs ``git --literal-pathspecs -C root`` with the shared index unless ``env`` says otherwise."""

    def __init__(self, root: Path):
        self.root = root
        self.shared_env = {k: v for k, v in os.environ.items() if k != "GIT_INDEX_FILE"}

    def git(self, args: list, *, env=None, input: Optional[bytes] = None, binary: bool = False) -> GitResult:
        return run_git(
            ["--literal-pathspecs", "-C", str(self.root), *args],
            env=self.shared_env if env is None else env, input=input, binary=binary,
        )

    def over_paths(self, args: list, paths: list, *, env=None, binary: bool = False) -> Optional[list]:
        """Run ``args -- <chunk>`` per chunk of ``paths``; the results, or ``None`` when any chunk failed."""
        out = []
        for chunk in _chunks(paths):
            res = self.git([*args, "--", *chunk], env=env, binary=binary)
            if not res.ok:
                return None
            out.append(res)
        return out


def _norm_conflicted(value) -> Optional[list]:
    if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
        return None
    out = set()
    for p in value:
        pure = PurePosixPath(p.replace("\\", "/"))
        if pure.is_absolute() or ".." in pure.parts or pure.as_posix() == ".":
            return None
        out.add(pure.as_posix())
    return sorted(out)


def _merge_tree(repo: _Repo, old: str, theirs: str, base: Optional[str] = None):
    """``(tree, conflicted names)`` of merging ``theirs`` into ``old``; ``None`` when git cannot compute it."""
    pinned = [f"--merge-base={base}"] if base else []
    res = repo.git(["merge-tree", "--write-tree", "--name-only", "-z", *pinned, old, theirs], binary=True)
    if res.returncode not in (0, 1):
        return None
    parts = res.stdout_bytes.split(b"\0")
    tree = parts[0].decode("ascii", "replace").strip()
    names = []
    if res.returncode == 1:
        for part in parts[1:]:
            if not part:
                break
            names.append(part.decode("utf-8", "replace"))
    return (tree, sorted(set(names))) if _SHA.match(tree) else None


def _read_resolved(resolved: Path, conflicted: list):
    """``(missing, marked)`` path lists over the conflicted paths under ``resolved``."""
    missing, marked = [], []
    for rel in conflicted:
        try:
            data = (resolved / rel).read_bytes()
        except OSError:
            missing.append(rel)
            continue
        if has_conflict_marker(data):
            marked.append(rel)
    return missing, marked


def _read_blobs(repo: _Repo, names: list) -> dict:
    """``{name: (blob sha, bytes)}`` for each ``<commit>:<path>`` name that has a blob, in one ``cat-file --batch`` spawn."""
    res = repo.git(["cat-file", "--batch"], input="".join(f"{n}\n" for n in names).encode("utf-8"), binary=True)
    out: dict = {}
    if not res.ok:
        return out
    raw, pos = res.stdout_bytes, 0
    for name in names:
        end = raw.find(b"\n", pos)
        if end < 0:
            break
        header, pos = raw[pos:end], end + 1
        if header.endswith(b" missing"):
            continue
        sha, kind, size = header.rsplit(b" ", 2)
        data, pos = raw[pos : pos + int(size)], pos + int(size) + 1
        if kind == b"blob":
            out[name] = (sha.decode("ascii"), data)
    return out


def _losing_blob(merged: bytes, ours: tuple, theirs: tuple) -> str:
    """The blob sha of the side ``merged`` did not take; each side is ``(sha, bytes)``."""
    from coordinator_core.ops.dispatch_emit.halted_run import HALT_HISTORY_FIELD

    if merged == ours[1]:
        return theirs[0]
    if merged == theirs[1]:
        return ours[0]

    def current(data: bytes) -> dict:
        return {k: v for k, v in json.loads(data.decode("utf-8")).items() if k != HALT_HISTORY_FIELD}

    return theirs[0] if current(merged) == current(ours[1]) else ours[0]


def _resolve_committed(repo: _Repo, old: str, theirs: str, paths: list) -> Optional[tuple]:
    """``({rel: bytes}, [{path, losing_blob}])`` resolving conflicted ``paths``, or ``None`` when any is neither a run record nor a plan one names."""
    from coordinator_core.ops.dispatch_emit import run_record_merge

    sides: dict = {}

    def read_sides(rels: list) -> dict:
        blobs = _read_blobs(repo, [f"{commit}:{rel}" for rel in rels for commit in (old, theirs)])
        for rel in rels:
            sides[rel] = (blobs.get(f"{old}:{rel}"), blobs.get(f"{theirs}:{rel}"))
        return {rel: tuple(side and side[1] for side in sides[rel]) for rel in rels}

    merged = run_record_merge.resolve_set(paths, read_sides)
    if merged is None:
        return None
    return merged, [{"path": rel, "losing_blob": _losing_blob(merged[rel], *sides[rel])} for rel in sorted(merged)]


def engine_resolved_plans(root: Path, ours: str, theirs: str) -> set:
    """The plan paths a merge of ``theirs`` into ``ours`` conflicts on and the engine resolves; empty otherwise."""
    from coordinator_core.ops.dispatch_emit import run_record_merge

    repo = _Repo(root)
    computed = _merge_tree(repo, ours, theirs)
    got = computed and _resolve_committed(repo, ours, theirs, computed[1])
    return {p for p in got[0] if not run_record_merge.is_run_record(p)} if got else set()


def halt_named_plans(root: Path, candidates: Iterable[str], commits: list) -> set:
    """The ``.md`` ``candidates`` that are the plan field of a ``halted.json`` committed in any of ``commits``.

    No spawn when there is no candidate. Only records whose text mentions a candidate are read.
    """
    from coordinator_core.ops.dispatch_emit import run_record_merge
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE
    from coordinator_core.session.record_homes import home_rel

    wanted = sorted({p for p in candidates if p.endswith(".md")})
    if not wanted:
        return set()
    repo = _Repo(root)
    hits: list = []
    for chunk in _chunks(wanted):
        # A JSON writer may have escaped non-ASCII, so both spellings are searched.
        needles = sorted({n for p in chunk for n in (p, json.dumps(p)[1:-1])})
        patterns = [arg for needle in needles for arg in ("-e", needle)]
        res = repo.git(["grep", "-l", "-z", "-F", *patterns, *commits, "--", home_rel("warp")], binary=True)
        if res.returncode in (0, 1):
            hits.extend(_nul_split(res.stdout_bytes))
    records = sorted({
        hit for hit in hits
        if PurePosixPath(hit).name == HALTED_FILE and run_record_merge.is_run_record(hit.partition(":")[2])
    })
    if not records:
        return set()
    named = set()
    for _sha, data in _read_blobs(repo, records).values():
        try:
            record = json.loads(data.decode("utf-8"))
        except ValueError:
            continue
        plan = record.get(HALT_PLAN_FIELD) if isinstance(record, dict) else None
        if isinstance(plan, str):
            named.add(plan)
    return named & set(wanted)


def _settle_plans(repo: _Repo, old: str, new: str, plans: list) -> Optional[tuple]:
    """``({rel: bytes}, {rel: worktree bytes}, {rel: (sha, bytes) in new})`` for dirty ``plans``, else ``None``.

    Worktree hunks that overlap no landed hunk are kept; where they overlap, the landed text applies.
    A plan absent from ``new`` or the worktree, or whose check-in form is unknown, refuses.
    """
    from coordinator_core.git.commit import checkin_form
    from coordinator_core.git.own_delta_merge import settle_over_landed

    blobs = _read_blobs(repo, [f"{commit}:{rel}" for rel in plans for commit in (old, new)])
    merged: dict = {}
    before: dict = {}
    committed: dict = {}
    for rel in plans:
        target, landed = repo.root / rel, blobs.get(f"{new}:{rel}")
        try:
            data = None if target.is_symlink() else _current_bytes(target)
        except OSError:
            data = None
        own = None if data is None else checkin_form(repo.root, rel, data)
        if own is None or landed is None:
            return None
        base = blobs.get(f"{old}:{rel}")
        out = settle_over_landed(base and base[1], landed[1], own)
        if own != data and b"\r\n" in data:
            out = out.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        merged[rel], before[rel], committed[rel] = out, data, landed
    return merged, before, committed


def _resolve_dirty(repo: _Repo, old: str, new: str, paths: list, contested: set) -> Optional[tuple]:
    """``({rel: bytes}, [{path, losing_blob}], {rel: worktree bytes}, settled plans)`` for dirty run records, else ``None``.

    Ours is the worktree, theirs the new commit. The worktree originals are stored as blobs, so a losing side stays readable.
    A plan whose record is not in ``paths``, and that is in ``contested`` (engine-resolved in this merge) or
    named by a halt record in ``new``, is settled hunk by hunk (``_settle_plans``), as is a plan in ``paths``
    that the winning record takes from ``new``.
    """
    from coordinator_core.ops.dispatch_emit import run_record_merge

    before: dict = {}
    committed: dict = {}

    def read_sides(rels: list) -> dict:
        blobs = _read_blobs(repo, [f"{new}:{rel}" for rel in rels])
        for rel in rels:
            try:
                before[rel] = _current_bytes(repo.root / rel)
            except OSError:
                before[rel] = None
            committed[rel] = blobs.get(f"{new}:{rel}")
        return {rel: (before[rel], committed[rel] and committed[rel][1]) for rel in rels}

    merged = run_record_merge.resolve_set(paths, read_sides)
    settled: list = []
    if merged is None:
        plans = [p for p in paths if not run_record_merge.is_run_record(p)]
        named = halt_named_plans(repo.root, [p for p in plans if p not in contested], [new])
        settled = sorted(p for p in plans if p in contested or p in named)
        if not settled:
            return None
        merged = run_record_merge.resolve_set([p for p in paths if p not in settled], read_sides)
        if merged is None:
            return None
    else:
        # A plan the winning record takes from `new` still keeps its clear hand edits.
        settled = sorted(
            p for p in merged
            if not run_record_merge.is_run_record(p) and merged[p] == committed[p][1] != before[p]
        )
    merged.update({rel: data for rel, data in before.items() if rel in merged and data == committed[rel][1]})
    if settled:
        got = _settle_plans(repo, old, new, settled)
        if got is None:
            return None
        merged.update(got[0])
        before.update(got[1])
        committed.update(got[2])
    rels = sorted(merged)
    stdin = "\n".join(str(repo.root / rel) for rel in rels).encode("utf-8")
    hashed = repo.git(["hash-object", "-w", "--no-filters", "--stdin-paths"], input=stdin)
    shas = hashed.stdout.split()
    if not hashed.ok or len(shas) != len(rels):
        return None
    losers = [
        {"path": rel,
         "losing_blob": sha if rel in settled else _losing_blob(merged[rel], (sha, before[rel]), committed[rel])}
        for rel, sha in zip(rels, shas)
    ]
    return merged, losers, before, set(settled)


def _build_commit(repo: _Repo, common_dir: Path, sources: dict, tree: str,
                  old: str, theirs: str, message: str) -> tuple:
    """``(new sha, None)`` from a private index, or ``(None, failure text)``. HEAD is not touched.

    ``sources`` maps each conflicted repo-relative path to the file holding its resolved bytes.
    """
    conflicted = sorted(sources)
    index = common_dir / f"commit-merge-{os.getpid()}.index"
    env = {**repo.shared_env, "GIT_INDEX_FILE": str(index)}
    try:
        if not repo.git(["read-tree", tree], env=env).ok:
            return None, "read-tree failed"
        modes: dict = {}
        for chunk in _chunks(conflicted):
            res = repo.git(["ls-tree", "-z", tree, "--", *chunk], env=env, binary=True)
            if not res.ok:
                return None, "ls-tree failed"
            for entry in _nul_split(res.stdout_bytes):
                meta, _, name = entry.partition("\t")
                modes[name] = meta.split(" ", 1)[0]
        if conflicted:
            stdin = "\n".join(str(sources[rel]) for rel in conflicted).encode("utf-8")
            hashed = repo.git(["hash-object", "-w", "--no-filters", "--stdin-paths"], env=env, input=stdin)
            shas = hashed.stdout.split()
            if not hashed.ok or len(shas) != len(conflicted):
                return None, "hash-object failed"
            info = b"".join(
                f"{modes.get(rel, '100644')} {sha}\t{rel}".encode("utf-8") + b"\0"
                for rel, sha in zip(conflicted, shas)
            )
            if not repo.git(["update-index", "-z", "--index-info"], env=env, input=info).ok:
                return None, "update-index failed"
        written = repo.git(["write-tree"], env=env)
        final = written.stdout.strip()
        if not written.ok or not _SHA.match(final):
            return None, "write-tree failed"
        from coordinator_core.ops.ceremony.git_native import commit_tree_merge

        made = commit_tree_merge(repo.root, final, [old, theirs], message)
        new = made.stdout.strip()
        if not made.ok or not _SHA.match(new):
            return None, "commit-tree failed: " + made.stderr.strip()
        return new, None
    finally:
        for suffix in ("", ".lock"):
            try:
                os.unlink(str(index) + suffix)
            except OSError:
                pass


def _current_bytes(target: Path) -> Optional[bytes]:
    """The file's bytes, or ``None`` when absent."""
    return target.read_bytes() if os.path.lexists(target) else None


def _restore_bytes(repo: _Repo, snapshot: dict, rels: Iterable[str]) -> list:
    """Write each folded path's pre-fold bytes back (``None`` = absent) only while it still holds what the fold wrote.

    ``snapshot[rel]`` is ``[before, written]``. Returns the paths a peer edited since, left as they are.
    """
    skipped = []
    for rel in rels:
        target = repo.root / rel
        before, written = snapshot[rel]
        try:
            current = _current_bytes(target)
            if current == before:
                continue
            if current != written:
                skipped.append(rel)
            elif before is None:
                target.unlink()
            else:
                target.write_bytes(before)
        except OSError:
            skipped.append(rel)
    return skipped


def _restore(repo: _Repo, old: str, synced: dict, status: dict, snapshot: dict, staged_entries: bytes = b"") -> list:
    """Return the synced paths to ``old``: index for all, worktree for checked-out, removed and folded ones; returns the folded paths left alone.

    ``staged_entries`` (``ls-files -s -z`` output) puts back index entries that differed from ``old``."""
    touched = synced["checked_out"] + synced["removed"] + synced["folded"]
    if touched:
        repo.over_paths(["reset", "-q", old], touched)
    if staged_entries:
        repo.git(["update-index", "-z", "--index-info"], input=staged_entries)
    skipped = _restore_bytes(repo, snapshot, synced["folded"])
    added = [p for p in synced["checked_out"] if status.get(p) == "A"]
    for rel in added:
        try:
            os.unlink(repo.root / rel)
        except OSError:
            pass
    back = [p for p in synced["checked_out"] + synced["removed"] if p not in added]
    if back:
        repo.over_paths(["checkout", old], back)
    return skipped


def _parse_raw(raw: bytes) -> tuple:
    """``(status, entries)`` from ``diff --raw -z`` output: ``status[path]`` a letter, ``entries[path]`` the ``(old, new)`` tree entries (``None`` = absent)."""
    tokens = _nul_split(raw)
    status, entries = {}, {}
    for i in range(0, len(tokens) - 1, 2):
        old_mode, new_mode, old_sha, new_sha, letter = tokens[i].lstrip(":").split(" ")[:5]
        rel = tokens[i + 1]
        status[rel] = letter[:1]
        entries[rel] = (
            None if int(old_mode, 8) == 0 else (int(old_mode, 8), old_sha),
            None if int(new_mode, 8) == 0 else (int(new_mode, 8), new_sha),
        )
    return status, entries


def _fold_dirty(repo: _Repo, dirty: list, entries: dict, snapshot: dict) -> tuple:
    """Fold theirs' hunks into the dirty worktree paths; ``(folded, unfoldable, hunks)``.

    ``hunks[path]`` lists the colliding base ranges of an unfoldable path. ``snapshot`` receives each path's prior bytes."""
    from coordinator_core.git.worktree_sync import sync_landed_paths

    plan, unfoldable = {}, []
    for rel in dirty:
        target = repo.root / rel
        try:
            snapshot[rel] = [_current_bytes(target), None]
        except OSError:
            unfoldable.append(rel)
            continue
        plan[rel] = entries[rel]
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit.superseded_draft import reclaim

    plan, reclaimed = reclaim(repo.root, resolve_git_common_dir(repo.root), plan)
    outcome = sync_landed_paths(repo.root, plan)
    folded = [*reclaimed, *outcome.head_equal, *outcome.rebased]
    for rel in folded:
        try:
            snapshot[rel][1] = _current_bytes(repo.root / rel)
        except OSError:
            snapshot[rel][1] = snapshot[rel][0]
    return folded, sorted([*outcome.refused, *unfoldable]), {p: list(h) for p, h in outcome.conflicts.items()}


def _halt_records(paths: set) -> set:
    """The ``halted.json`` run records in ``paths``; a line fold of these can drop a halt, so they never take it."""
    if not paths:
        return set()
    from coordinator_core.ops.dispatch_emit import run_record_merge
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    return {p for p in paths if PurePosixPath(p).name == HALTED_FILE and run_record_merge.is_run_record(p)}


def _sync_shared(repo: _Repo, old: str, new: str, records: dict) -> tuple:
    """Move the shared index/worktree from ``old`` to ``new`` for the paths the merge changes.

    Returns ``(synced, status, staged_before, snapshot, failure)``; ``failure`` is ``None`` on success,
    a ``dirty-target`` refusal dict, or a failure text. A dirty path is folded by ``sync_landed_paths``
    before any index or clean-path step runs; ``snapshot`` holds the bytes to put back. A staged or
    unfoldable run record or settleable plan is resolved instead. ``records`` supplies ``contested``
    (the conflict paths the engine resolved) and receives ``resolved`` (the reply entries) and
    ``staged_entries`` (the index entries to put back on a later refusal).
    """
    synced = {"checked_out": [], "removed": [], "folded": []}
    snapshot: dict = {}
    res = repo.git(["diff", "--raw", "--no-renames", "--no-abbrev", "-z", old, new], binary=True)
    if not res.ok:
        return synced, {}, set(), snapshot, "diff old new failed"
    status, entries = _parse_raw(res.stdout_bytes)
    changed = sorted(status)
    cached = repo.git(["diff", "--cached", "--name-only", "-z", old], binary=True)
    if not cached.ok:
        return synced, status, set(), snapshot, "diff --cached old failed"
    staged_before = set(_nul_split(cached.stdout_bytes))
    left_staged = [p for p in changed if p in staged_before]
    staged_refusal = _refuse_dirty({"unfoldable": [], "staged": left_staged}) if left_staged else None
    if left_staged:
        from coordinator_core.ops.dispatch_emit import run_record_merge

        if not all(run_record_merge.is_run_record(p) or p.endswith(".md") for p in left_staged):
            return synced, status, staged_before, snapshot, staged_refusal
    if not changed:
        return synced, status, staged_before, snapshot, None
    dirty_runs = repo.over_paths(["diff", "--name-only", "-z", old], changed, binary=True)
    if dirty_runs is None:
        return synced, status, staged_before, snapshot, "diff old failed"
    dirty = {p for r in dirty_runs for p in _nul_split(r.stdout_bytes)}
    dirty |= {p for p in changed if status[p] == "A" and os.path.lexists(repo.root / p)}
    dirty -= set(left_staged)
    halts = _halt_records(dirty)
    folded, unfoldable, hunks = _fold_dirty(repo, sorted(dirty - halts), entries, snapshot)
    unfoldable = sorted([*unfoldable, *halts])
    problem = sorted([*left_staged, *unfoldable])
    resolution, staged_entries = None, b""
    if problem:
        resolution = _resolve_dirty(repo, old, new, problem, records["contested"])
        if resolution is not None and left_staged:
            listed = repo.over_paths(["ls-files", "-s", "-z"], left_staged, binary=True)
            staged_entries = b"".join(r.stdout_bytes for r in listed or [])
            unstaged = repo.over_paths(["diff", "--name-only", "-z"], left_staged, binary=True)
            # Index bytes that differ from the worktree are a third side the rule never read.
            if len(_nul_split(staged_entries)) != len(left_staged) or unstaged is None or any(
                r.stdout_bytes for r in unstaged
            ):
                resolution = None
        if resolution is None:
            skipped = _restore_bytes(repo, snapshot, folded)
            if left_staged:
                return synced, status, staged_before, snapshot, _refuse_dirty(
                    {"unfoldable": [], "staged": left_staged}, skipped)
            return synced, status, staged_before, snapshot, _refuse_dirty(
                {"unfoldable": unfoldable, "staged": [], "hunks": hunks}, skipped)
    merged, losers, before, settled = resolution or ({}, [], {}, set())
    for rel in merged:
        snapshot[rel] = [before[rel], None]
    records.update(resolved=losers, staged_entries=staged_entries)
    synced["folded"] = [*folded, *sorted(merged)]
    for rel in changed:
        if rel in dirty or rel in merged:
            continue
        synced["removed" if status[rel] == "D" else "checked_out"].append(rel)
    steps = (
        ("folded", ["reset", "-q", new]),
        ("removed", ["rm", "-q"]),
        ("checked_out", ["checkout", new]),
    )
    for key, args in steps:
        if synced[key] and repo.over_paths(args, synced[key]) is None:
            return synced, status, staged_before, snapshot, f"{args[0]} failed"
    if merged:
        for rel, data in merged.items():
            try:
                (repo.root / rel).write_bytes(data)
            except OSError:
                return synced, status, staged_before, snapshot, f"write failed: {rel}"
            snapshot[rel][1] = data
        # A settled plan's index entry stays at `new`; its kept hand edits are unstaged dirt.
        staged = sorted(set(merged) - settled)
        if repo.over_paths(["update-index", "--add"], staged) is None:
            return synced, status, staged_before, snapshot, "update-index failed"
    return synced, status, staged_before, snapshot, None


def commit_merge(root: Path, params: dict) -> dict:
    theirs_ref, message, expected = params.get("theirs_ref"), params.get("message"), params.get("expected_head")
    resolved_dir = params.get("resolved_dir")
    conflicted = _norm_conflicted(params.get("conflicted"))
    base_ref = params.get("merge_base")
    if base_ref is not None and (not isinstance(base_ref, str) or not base_ref or base_ref.startswith("-")):
        why = "merge_base must be a commit ref"
        return _refuse("bad-params", why, why, _NEXT_MERGE_BASE)
    invalid = [name for name, ok in (
        ("theirs_ref", isinstance(theirs_ref, str) and bool(theirs_ref) and not theirs_ref.startswith("-")),
        ("resolved_dir", isinstance(resolved_dir, str) and bool(resolved_dir)),
        ("conflicted", conflicted is not None),
        ("message", isinstance(message, str) and bool(message.strip())),
        ("expected_head", isinstance(expected, str) and bool(_SHA.match(expected))),
    ) if not ok]
    if invalid:
        return _refuse("bad-params", "theirs_ref, resolved_dir, conflicted, message and a full-sha expected_head are required",
                       f"missing or invalid params: {', '.join(invalid)}", _NEXT_PARAMS)
    resolved = Path(resolved_dir)
    resolved = (resolved if resolved.is_absolute() else root / resolved).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        return _refuse("bad-params", "resolved_dir is outside the repo",
                       f"resolved_dir is outside the repo: {resolved_dir}", _NEXT_RESOLVED_DIR)

    repo = _Repo(root)
    refs = ["--git-common-dir", "HEAD", f"{theirs_ref}^{{commit}}"] + ([f"{base_ref}^{{commit}}"] if base_ref else [])
    heads = repo.git(["rev-parse", "--path-format=absolute", *refs])
    lines = heads.stdout.splitlines()
    if not heads.ok or len(lines) != len(refs):
        refs_named = f"theirs_ref {theirs_ref}" + (f" and merge_base {base_ref}" if base_ref else "")
        return _refuse("bad-params", "cannot resolve HEAD, theirs_ref and merge_base",
                       f"cannot resolve HEAD with {refs_named}", _NEXT_REFS)
    git_common, old, theirs = Path(lines[0]), lines[1], lines[2]
    base = lines[3] if base_ref else None
    if old != expected:
        return _refuse("head-moved", {"expected": expected, "actual": old},
                       f"HEAD is {old[:12]}, not expected_head {expected[:12]}", _NEXT_HEAD)

    computed = _merge_tree(repo, old, theirs, base)
    if computed is None:
        return _refuse("bad-params", "merge-tree could not compute the merge",
                       f"git merge-tree could not merge {theirs_ref} into HEAD {old[:12]}", _NEXT_MERGE_TREE)
    tree, actual = computed
    engine, losers = {}, []
    if actual != conflicted:
        extra = [p for p in actual if p not in conflicted]
        gone = [p for p in conflicted if p not in actual]
        got = _resolve_committed(repo, old, theirs, extra) if extra and not gone else None
        if got is None:
            room = _room(_NEXT_CONFLICTS) - _cost("conflict set differs; new: ; gone: ")
            share = room // 2 if extra and gone else room
            parts = [f"{label}: {_listed(paths, share)}" for label, paths in (("new", extra), ("gone", gone)) if paths]
            return _refuse("conflict-set-changed", {"new": extra, "gone": gone},
                           "conflict set differs; " + "; ".join(parts), _NEXT_CONFLICTS)
        engine, losers = got
    missing, marked = _read_resolved(resolved, conflicted)
    if missing:
        return _refuse("resolved-missing", missing,
                       _named("no resolved file for: ", missing, _NEXT_MISSING), _NEXT_MISSING)
    if marked:
        return _refuse("conflict-marker", marked,
                       _named("conflict markers remain in: ", marked, _NEXT_MARKER), _NEXT_MARKER)

    sources = {rel: resolved / rel for rel in conflicted}
    private = git_common / f"commit-merge-{os.getpid()}.resolved"
    try:
        if engine:
            private.mkdir(exist_ok=True)
        for number, (rel, data) in enumerate(engine.items()):
            sources[rel] = private / str(number)
            sources[rel].write_bytes(data)
        new, failure = _build_commit(repo, git_common, sources, tree, old, theirs, message)
    finally:
        shutil.rmtree(private, ignore_errors=True)
    if new is None:
        return _refuse("sync-failed", failure, f"could not build the merge commit: {failure}", _NEXT_SYNC)

    records: dict = {"resolved": [], "staged_entries": b"", "contested": set(engine)}
    synced, status, staged_before, snapshot, failure = _sync_shared(repo, old, new, records)
    refusal = None
    if isinstance(failure, dict):
        return failure
    if failure is None:
        after = repo.git(["diff", "--cached", "--name-only", "-z", new], binary=True)
        if not after.ok:
            failure = "diff --cached new failed"
        else:
            extra = sorted(set(_nul_split(after.stdout_bytes)) - staged_before
                           - {entry["path"] for entry in records["resolved"]})
            if extra:
                refusal = _refuse("unexpected-staged", extra,
                                  _named("paths were staged during the merge: ", extra, _NEXT_UNEXPECTED),
                                  _NEXT_UNEXPECTED)
    if failure is None and refusal is None:
        subject = message.strip().splitlines()[0]
        moved = repo.git(["update-ref", "-m", f"commit (merge): {subject}", "HEAD", new, old])
        if moved.ok:
            reply = {"ok": True, "commit": new, "parents": [old, theirs], "synced": synced}
            resolved_records = losers + records["resolved"]
            if resolved_records:
                reply["run_records_resolved"] = resolved_records
            return reply
        stderr = moved.stderr.strip()
        refusal = _refuse("head-moved", stderr,
                          f"HEAD did not move from {old[:12]}: {_one_line(stderr) or 'update-ref failed'}", _NEXT_CAS)
    skipped = _restore(repo, old, synced, status, snapshot, records["staged_entries"])
    out = refusal or _refuse("sync-failed", failure, f"could not sync the shared tree: {failure}", _NEXT_SYNC)
    if skipped:
        out["detail"] = {"cause": out.get("detail"), "restore_skipped": skipped}
        cause = refusal_brief.fit(out["reason"], _room(out["next"]) // 2)
        note = "; not restored: "
        out["reason"] = cause + note + _listed(skipped, _room(out["next"]) - _cost(cause) - _cost(note))
    return out


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.commit_merge": one merge-tree, one private-index build, one pre-move sync, one CAS update-ref."""
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    params = params if isinstance(params, dict) else {}
    root = main_worktree_root(Path(repo_root))
    return commit_merge(root, params)
