"""`dispatch.measured_rev`: a candidate commit of HEAD plus the run's write set, and the
drift check that tells a landing gate whether the recorded measurement still holds."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from coordinator_core.git import checkin_attrs, commit
from coordinator_core.git.git_dir import resolve_git_dir
from coordinator_core.git.git_objects import flush_object_batch, object_batch, write_object
from coordinator_core.git.git_state import head_sha, read_tree_spine
from coordinator_core.git.scoped_changed import scoped_changed
from coordinator_core.git.tree_spine import (
    _ABSENT,
    _rewrite_head_spine,
    _synthesize_absent_spine_dirs,
)
from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.ask_contract import (
    MEASURED_REV_OP,
    MEASURED_REV_RECORD,
    measured_rev_record_path,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.landing_reach import foreign_dirt, reach_paths, seeds_for_landing

_GLOB_CHARS = frozenset("*?[")
_TREE_MODE = 0o40000
_GITLINK_MODE = 0o160000


class MeasuredRevRefused(ValueError):
    """Typed refusal: the candidate commit cannot be built faithfully. Nothing was written
    to a ref or the index."""


_LITERAL_PATHSPEC = ":(literal)"


def _unwrap_literal(raw: str) -> str:
    """`raw` without git's `:(literal)` pathspec prefix: the path it names, glob characters taken as literal."""
    text = str(raw)
    return text[len(_LITERAL_PATHSPEC):] if text.startswith(_LITERAL_PATHSPEC) else text


def _normalise(raw: str) -> str:
    rel = _unwrap_literal(raw).replace("\\", "/")
    parts = rel.split("/")
    if not rel or rel.startswith("/") or (len(rel) > 1 and rel[1] == ":") or ".." in parts or "" in parts or "." in parts:
        raise MeasuredRevRefused(f"{raw!r} is not a repo-relative file path")
    if ".git" in (p.lower() for p in parts):
        raise MeasuredRevRefused(f"{raw!r} is inside .git")
    return rel


def _partition_git_paths(paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """`(kept, dropped_git)`: `paths` split once, a path with a `.git` part (any case) going to the
    second list; every other path, malformed ones included, stays for `_normalise` to judge."""
    from coordinator_core.ops.dispatch_emit.run_write_set import has_git_part

    kept: list[str] = []
    dropped: list[str] = []
    for p in paths:
        (dropped if has_git_part(p) else kept).append(p)
    return kept, dropped


def _blob_sha(data: bytes) -> str:
    digest = hashlib.sha1(b"blob %d\0" % len(data))
    digest.update(data)
    return digest.hexdigest()


def _run_landing_paths(root: Path, run_id: str) -> list[str]:
    """The run's own recorded write set (`run_write_set`, in-run widened paths and every stage-manifest
    row's `writes`, which a re-plan can append after `review_declared_paths` was fixed) as measurable
    file paths. Run-owned artifacts, directories, globs, symlinks and malformed entries are skipped;
    empty when the run has no record dir."""
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths
    from coordinator_core.ops.dispatch_emit.run_artifact_ownership import own_artifact_paths
    from coordinator_core.ops.dispatch_emit.run_write_set import run_write_set

    found = list(run_write_set(root, run_id, ""))
    for home in dict.fromkeys((record_dir(root, run_id), root / RUN_DIR_ROOT / run_id)):
        found.extend(widened_paths(home))
        found.extend(land_run._manifest_declared(home / "manifest.json")[0])
    if not found:
        return []
    owned = own_artifact_paths(root, run_id).covers
    out: list[str] = []
    for raw in found:
        try:
            rel = _normalise(raw)
        except MeasuredRevRefused:
            continue
        target = root / rel
        if _GLOB_CHARS & set(rel) or owned(rel) or target.is_symlink() or target.is_dir():
            continue
        out.append(rel)
    return out


def _withheld_paths(root: Path, run_id: str) -> frozenset[str]:
    """Paths the EM withheld through `workflow.revise withhold_paths`, read from the run's record dirs."""
    from coordinator_core.ops.dispatch_emit import run_withhold
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    homes = dict.fromkeys((record_dir(root, run_id), root / RUN_DIR_ROOT / run_id))
    return frozenset(p.replace("\\", "/") for p in run_withhold.read(homes))


def _drop_unmeasurable(root: Path, run_id: str, rels: Sequence[str], spine: Dict[str, Any]) -> list[str]:
    """`rels` minus withheld paths and minus untracked paths git ignores (a per-machine build product
    is never part of a landing set). A path in HEAD or the index is tracked and stays, whatever
    .gitignore says; an ignore verdict the matcher cannot reproduce keeps the path."""
    withheld = _withheld_paths(root, run_id)
    kept = [r for r in rels if r not in withheld]
    untracked = [r for r in kept if r.rpartition("/")[2] not in spine.get(r.rpartition("/")[0], {})]
    if not untracked:
        return kept
    from coordinator_core.git.git_state import read_index_paths
    from coordinator_core.git.ignore_match import IgnoreMatcher

    try:
        indexed = read_index_paths(root)
    except ValueError:
        return kept
    matcher = IgnoreMatcher(root)
    ignored = {r for r in untracked if r not in indexed and matcher.ignored(r, False) is True}
    return [r for r in kept if r not in ignored]


def _unchanged_from_base(root: Path, rels: Sequence[str], spine: Dict[str, Any]) -> frozenset[str]:
    """The tracked `rels` whose content is the base's: the index entry names HEAD's blob and mode and the
    worktree file stat-matches that entry. Decided from the index alone, never by hashing worktree bytes,
    since a clean-filtered file (LFS) is smudged and its raw bytes never hash to the stored blob. An
    unreadable or unusual index answers empty, so nothing is skipped."""
    from coordinator_core.git.git_index import IndexParseError, parse_index_identity, scoped_status

    split = {r: r.rpartition("/") for r in rels}
    tracked = [r for r, (parent, _, leaf) in split.items() if leaf in spine.get(parent, {})]
    if not tracked:
        return frozenset()
    try:
        entries = parse_index_identity(root, wanted=tracked)
        verdicts = scoped_status(root, tracked)
    except (IndexParseError, OSError):
        return frozenset()
    same = set()
    for rel in tracked:
        parent, _, leaf = split[rel]
        head_entry = spine[parent][leaf]
        cached = entries.get(rel)
        if cached is not None and verdicts.get(rel) == "clean" and (cached.mode, cached.sha) == (head_entry[0], head_entry[1]):
            same.add(rel)
    return frozenset(same)


def _refuse_changed_declared_excluded(
    root: Path, run_id: str, declared: Sequence[str], kept: Sequence[str], spine: Dict[str, Any],
) -> None:
    """Invariant backstop: a declared path the measure dropped, that is neither withheld nor an untracked
    gitignored file, and whose worktree differs from HEAD (edited, untracked or deleted), raises
    `MeasuredRevRefused` naming it."""
    kept_set = set(kept)
    withheld = _withheld_paths(root, run_id)
    dropped = [r for r in dict.fromkeys(declared) if r not in kept_set and r not in withheld]
    changed: list[str] = []
    for rel in dropped:
        parent, _, leaf = rel.rpartition("/")
        head_entry = spine.get(parent, {}).get(leaf)
        target = root / rel
        if target.is_symlink() or target.is_dir():
            continue
        if not target.exists():
            if head_entry is not None:
                changed.append(rel)
            continue
        if head_entry is None:
            changed.append(rel)
            continue
        try:
            if head_entry[1] != _blob_sha(target.read_bytes()):
                changed.append(rel)
        except OSError:
            changed.append(rel)
    untracked = [r for r in changed if r.rpartition("/")[2] not in spine.get(r.rpartition("/")[0], {})]
    if untracked:
        from coordinator_core.git.git_state import read_index_paths
        from coordinator_core.git.ignore_match import IgnoreMatcher

        try:
            indexed = read_index_paths(root)
        except ValueError:
            indexed = None
        if indexed is not None:
            matcher = IgnoreMatcher(root)
            ignored = {r for r in untracked if r not in indexed and matcher.ignored(r, False) is True}
            changed = [r for r in changed if r not in ignored]
    if changed:
        raise MeasuredRevRefused(
            "declared path changed but excluded from the measured image: " + ", ".join(sorted(changed))
        )


def touched_record_path(repo_root: Path, run_id: str) -> Path:
    """The run's measured-paths file, beside its `measured-rev.json`."""
    return measured_rev_record_path(repo_root, run_id).with_name("measured-touched.json")


def touched_paths(repo_root: Path, run_id: str) -> list:
    """The paths the run's last measurement covered (`touched_record_path`), declared or not; [] when
    the record is absent or unreadable."""
    try:
        data = json.loads(touched_record_path(repo_root, run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, str)] if isinstance(data, list) else []


def _journal_records_write(root: Path, run_id: str, path: str) -> bool:
    """The run's own edit journal holds an entry for `path`. False when the journal cannot be read."""
    try:
        from coordinator_core.ops.dispatch_emit import own_edit_journal

        return bool(own_edit_journal.entries(record_dir(root, run_id)).get(path))
    except Exception:  # noqa: BLE001 -- an unreadable journal records no write
        return False


def _run_owning_root(root: Path, run_id: str) -> Path:
    """The checkout that holds the run's record dir: `root` when it does, else the nearest enclosing
    checkout (a `.git` entry) that does, else `root`. Stat-only; a nested clone never forks the record."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    def holds(p: Path) -> bool:
        return (p / RECORD_DIR_ROOT / run_id).is_dir() or (p / RUN_DIR_ROOT / run_id).is_dir()

    if holds(root):
        return root
    for parent in root.parents:
        if (parent / ".git").exists() and holds(parent):
            return parent
    return root


def manifest_declared_paths(root: Path, run_id: str) -> list[str] | None:
    """The run manifest's `review_declared_paths` list, or None when the manifest is absent, unreadable
    or carries no list of strings. Raises ValueError on an unsafe `run_id`."""
    owning = _run_owning_root(root, run_id)
    manifest = measured_rev_record_path(owning, run_id).with_name("manifest.json")
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    declared = data.get("review_declared_paths") if isinstance(data, dict) else None
    if not isinstance(declared, list) or not all(isinstance(p, str) for p in declared):
        return None
    return declared


def _undetermined_writers(root: Path, run_id: str, paths: Sequence[str]) -> dict[str, bool]:
    if not paths:
        return {}

    from coordinator_core.ops.warp_run_deliverable import record_sizing_rel
    from coordinator_core.ops.dispatch_emit import halted_hold_release, hunk_provenance, sibling_claims
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_resume_record import RESUME_FILE, bounded_json_object, resolve_fingerprint_plan

    from coordinator_core.ops.dispatch_emit.plan_bind_contract import bound_plan

    directory = record_dir(root, run_id)
    resume = bounded_json_object(directory / RESUME_FILE) or {}
    bound = bound_plan(root, run_id)
    own_plan = bound.plan_path if bound else resume.get("resume_plan_rel")
    if not isinstance(own_plan, str) or not own_plan.strip():
        sizing = record_sizing_rel(root, run_id)
        own_plan = resolve_fingerprint_plan(root, directory, sizing) if sizing else None

    writers = {}
    token = hunk_provenance._OWNER_BATCH.set({"paths": frozenset(paths), "holds": None, "halted": None})
    try:
        with hunk_provenance.invariants_scope(root, run_id), halted_hold_release.release_scope():
            for path in paths:
                try:
                    writers[path] = hunk_provenance._other_writer(root, run_id, path, own_plan)
                except sibling_claims.LiveIndexUnavailable as exc:
                    raise MeasuredRevRefused(f"{path}: holder list unavailable, repeat ({exc})") from exc
                except (OSError, ValueError) as exc:
                    raise MeasuredRevRefused(f"{path}: other-writer provenance could not be read ({exc})") from exc
    finally:
        hunk_provenance._OWNER_BATCH.reset(token)
    return writers


def _clean_filtered_head_blobs(root: Path, blobs: Mapping[str, str]) -> set[str]:
    """The `blobs` paths proven unchanged: worktree and index match HEAD, HEAD's entry is the recorded
    blob, and HEAD did not move while this read. In-process (`scoped_changed`, `read_tree_spine`,
    `head_sha`): no spawn and no filter run. Empty when any of it cannot be decided."""
    base = head_sha(root, fresh=True)
    paths = list(blobs)
    status = scoped_changed(root, paths, (), ())
    if status is None or base is None:
        return set()
    spine = read_tree_spine(root, paths)
    if spine is None or head_sha(root, fresh=True) != base:
        return set()
    changed, untracked = status
    clean = set()
    for path in blobs.keys() - changed - set(untracked):
        parent, _, leaf = path.rpartition("/")
        entry = spine.get(parent, {}).get(leaf)
        if entry is not None and entry[1] == blobs[path]:
            clean.add(path)
    return clean


def measured_rev(run_id: str, paths: Sequence[str], repo_root: Path | str | None = None) -> Dict[str, Any]:
    """Params `run_id`, `paths`; returns a dict keyed by `MEASURED_REV_KEYS`
    (`sha`, `base_sha`, `paths`, `removed`, `blobs`, `tree`) plus `reach_dirt`: tracked
    paths the landing set's tests can read, outside the set, that differ from HEAD. Moves no ref, writes no index.
    Spawns nothing, except one batched `git hash-object` for the paths the in-process check-in refuses
    (`FilterUnsupported`, e.g. CRLF bytes under a text pin): their blob is the one git itself produces.
    Beside the record it writes `touched_record_path`: the sorted paths measured, which
    `clean_overlay_verify.check_verdict` ties to the landing set.
    When a measured path also carries hunks outside the run's write_baseline delta (a peer's,
    `hunk_provenance.peer_split`) the record adds `peer_hunks` `{path: {owner, lines, split}}`, and `overlay_sha`:
    a second candidate whose split paths hold only HEAD plus the run's own hunks. A declared path the
    run never rewrote (`hunk_provenance.untouched_declared`) is never a peer's: the record lists it as
    `untouched_declared`, and it stays out of `split` so every candidate carries its in-tree bytes. The record is replaced per
    run_id and measures `paths` unioned with the run's own recorded write set (`_run_landing_paths`), so a re-run re-measures the current landing set; a
    path outside both stays unmeasured. A recorded-set path that is not in `paths` and is unchanged from base
    (`_unchanged_from_base`) is left out of the measure, so an untouched filter-driven asset is never
    checked in; the test-reach scan still covers it. A withheld path and an untracked gitignored path are
    dropped from that union and never read. Raises `MeasuredRevRefused` for no HEAD, an unmeasurable test
    reach, a path outside the repo, a directory, glob or submodule path in `paths`, or an unsupported
    checkin filter. A requested path under a `filter.*.clean` driver reuses its HEAD blob and is listed in
    `filtered_head` only when worktree, index and HEAD are proven unchanged; no HEAD entry, a dirty
    worktree or a staged change refuses "clean filter requires a verified unchanged HEAD blob" unless the
    path is a declared write of the run: that path rides the same batched `git hash-object` (git's own
    clean filter, e.g. the LFS pointer) and the record adds `filtered_worktree` `{path: raw-bytes blob sha}`
    for `measured_rev_drift`.
    `repo_root` defaults to the current directory."""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    # Trap: called for its ValueError on an unsafe run_id, so `_run_owning_root` never stats a path built from it.
    measured_rev_record_path(root, run_id)
    root = _run_owning_root(root, run_id)
    record = measured_rev_record_path(root, run_id)
    base = head_sha(root, fresh=True)
    if base is None:
        raise MeasuredRevRefused("no HEAD commit to measure against")
    declared = [_unwrap_literal(d) for d in _run_landing_paths(root, run_id)]
    kept_paths, dropped_git = _partition_git_paths(paths)
    if dropped_git:
        print(f"measured_rev advisory: dropped .git path(s) from the measured set: {', '.join(dropped_git)}", file=sys.stderr)
    rels = sorted({_normalise(p) for p in kept_paths} | set(declared))
    from coordinator_core.ops.dispatch_emit import land_deadline
    from coordinator_core.ops.dispatch_emit.landing_integrity import _cached_parse_finding

    spine = read_tree_spine(root, rels)
    if spine is None:
        raise MeasuredRevRefused("HEAD's tree spine could not be read")
    rels = _drop_unmeasurable(root, run_id, rels, spine)
    requested = {_normalise(p) for p in kept_paths}
    skipped = _unchanged_from_base(root, [r for r in rels if r not in requested], spine)
    landing = rels
    rels = [r for r in rels if r not in skipped]
    _refuse_changed_declared_excluded(root, run_id, [d for d in declared if d not in skipped], rels, spine)

    gitdir = resolve_git_dir(root)
    assembled: Dict[str, object] = {}
    written: list[str] = []
    changed: list[str] = []
    removed: list[str] = []
    blobs: Dict[str, str] = {}
    broken = []
    refused: list = []
    filtered: dict[str, str] = {}
    declared_set = set(declared)
    raw_sha_by_rel: dict[str, str] = {}
    declared_new: list[str] = []
    filtered_entries: dict[str, tuple[int, str]] = {}
    filtered_worktree: dict[str, str] = {}

    def _record_entry(rel: str, head_entry: Any, sha: str) -> None:
        mode = head_entry[0] if head_entry is not None else commit._mode_for(root / rel)
        assembled[rel] = (mode, sha)
        written.append(rel)
        if head_entry is None or head_entry[1] != sha:
            changed.append(rel)
        blobs[rel] = sha

    with object_batch():
        for rel in rels:
            target = root / rel
            parent, _, leaf = rel.rpartition("/")
            head_entry = spine.get(parent, {}).get(leaf)
            if head_entry is not None and head_entry[0] in (_TREE_MODE, _GITLINK_MODE):
                raise MeasuredRevRefused(f"{rel} is a directory or submodule in HEAD")
            if target.is_symlink():
                raise MeasuredRevRefused(f"{rel} is a symlink")
            if target.is_dir():
                raise MeasuredRevRefused(f"{rel} is a directory")
            if not target.exists():
                if _GLOB_CHARS & set(rel):
                    raise MeasuredRevRefused(f"{rel} looks like a glob, not one file path")
                removed.append(rel)
                if head_entry is not None:
                    assembled[rel] = _ABSENT
                continue
            try:
                raw = target.read_bytes()
                if rel.endswith(".py"):
                    land_deadline.check("measured_rev.parse")
                    found = _cached_parse_finding(root, rel, raw)
                    if found:
                        broken.append(found)
                data = commit._checkin_bytes(root, rel, raw)
            except commit.FilterUnsupported as exc:
                if _is_clean_driver(exc):
                    if head_entry is None:
                        if rel not in declared_set:
                            raise MeasuredRevRefused(str(exc)) from exc
                        raw_sha_by_rel[rel] = _blob_sha(raw)
                        declared_new.append(rel)
                        continue
                    raw_sha_by_rel[rel] = _blob_sha(raw)
                    filtered_entries[rel] = (head_entry[0], head_entry[1])
                    filtered[rel] = head_entry[1]
                    _record_entry(rel, head_entry, head_entry[1])
                    continue
                refused.append((rel, head_entry))
                continue
            except OSError as exc:
                raise MeasuredRevRefused(f"{rel} is unreadable: {exc}") from exc
            if head_entry is not None and head_entry[1] == _blob_sha(data):
                sha = head_entry[1]
            else:
                sha = write_object(gitdir, b"blob", data)
            _record_entry(rel, head_entry, sha)

        declared_unproven: list[str] = []
        if filtered:
            unproven = filtered.keys() - _clean_filtered_head_blobs(root, filtered)
            undeclared_unproven = unproven - declared_set
            staying = filtered.keys() - unproven
            if undeclared_unproven or (staying and head_sha(root, fresh=True) != base):
                raise MeasuredRevRefused(
                    "clean filter requires a verified unchanged HEAD blob for: "
                    + ", ".join(sorted(undeclared_unproven or staying))
                )
            declared_unproven = sorted(unproven & declared_set)
        to_hash = [*(r for r, _ in refused), *declared_new, *declared_unproven]
        if to_hash:
            try:
                git_blobs = commit.hash_worktree_blobs_via_spawn(to_hash, cwd=root)
            except commit.CommitRefused as exc:
                raise MeasuredRevRefused(str(exc)) from exc
            for rel, head_entry in refused:
                _record_entry(rel, head_entry, git_blobs[rel])
            for rel in declared_new:
                _record_entry(rel, None, git_blobs[rel])
                filtered_worktree[rel] = raw_sha_by_rel[rel]
            for rel in declared_unproven:
                mode, head_blob = filtered_entries[rel]
                blob = git_blobs[rel]
                assembled[rel] = (mode, blob)
                blobs[rel] = blob
                if blob != head_blob:
                    changed.append(rel)
                del filtered[rel]
                filtered_worktree[rel] = raw_sha_by_rel[rel]
        if broken:
            raise MeasuredRevRefused(
                "measured-rev refused: py-unparseable: " + "; ".join(f"{f.path} {f.detail}" for f in broken)
            )
        filled = _synthesize_absent_spine_dirs(spine, assembled)
        if filled is None:
            raise MeasuredRevRefused("a written path's parent collides with a non-directory in HEAD")
        root_tree = _rewrite_head_spine(gitdir, filled, assembled)
        if root_tree is None:
            raise MeasuredRevRefused("the tree spine could not be rewritten for these paths")

        name, email = commit._identity(root)
        who = f"{name} <{email}> {commit._stamp()}"
        body = f"tree {root_tree}\nparent {base}\nauthor {who}\ncommitter {who}\n\nmeasured-rev {run_id}\n"
        cand = write_object(gitdir, b"commit", body.encode("utf-8", "surrogateescape"))
        from coordinator_core.ops.dispatch_emit.hunk_provenance import UNKNOWN_OWNER, peer_split

        untouched: list = []
        undetermined: list = []
        unattributable: dict = {}
        split, unsettled = peer_split(
            root, run_id, changed, untouched=untouched, undetermined=undetermined, unattributable=unattributable,
        )
        from coordinator_core.ops.dispatch_emit.unclaimed_dirt_stage import touched_own_split

        for p, e in touched_own_split(root, run_id, [c for c in changed if c not in split and c not in untouched]).items():
            split[p] = e
            unsettled.pop(p, None)
        undetermined = sorted(p for p in undetermined if p not in split)
        absent_at_head: dict = {}
        from coordinator_core.ops.dispatch_emit import own_delta_live

        other_writer = _undetermined_writers(root, run_id, undetermined)
        for p in undetermined:
            unsettled.pop(p, None)
            if not other_writer[p]:
                unattributable.pop(p, None)
                continue
            head_entry = spine.get(p.rpartition("/")[0], {}).get(p.rpartition("/")[2])
            own_sha = own_delta_live.own_blob(root, run_id, p)
            if own_sha is not None:
                if own_sha != assembled.get(p, (None, None))[1]:
                    split[p] = {"blob": own_sha, "owner": UNKNOWN_OWNER, "lines": "unreadable"}
                    unattributable[p] = "unreadable"
                continue
            reason = unattributable.get(p) or "unreadable"
            unattributable[p] = reason
            if p in declared_set or _journal_records_write(root, run_id, p):
                continue
            if head_entry is None:
                absent_at_head[p] = _ABSENT
                continue
            raise MeasuredRevRefused(
                f"{p}: other-writer evidence exists and the run's own edit journal records no write; "
                f"its hunks are unattributable ({reason})"
            )
        overlay_sha = None
        if split or absent_at_head:
            tree = _rewrite_head_spine(
                gitdir, filled,
                {**assembled, **{p: (assembled[p][0], e["blob"]) for p, e in split.items()}, **absent_at_head},
            )
            if tree is not None:
                obody = f"tree {tree}\nparent {base}\nauthor {who}\ncommitter {who}\n\nmeasured-rev {run_id} peer-free overlay\n"
                overlay_sha = write_object(gitdir, b"commit", obody.encode("utf-8", "surrogateescape"))
        flush_object_batch()

    result = {
        "sha": cand, "base_sha": base, "paths": written, "removed": removed, "blobs": blobs, "tree": root_tree,
    }
    try:
        result["reach_dirt"] = foreign_dirt(root, reach_paths(root, seeds_for_landing(root, landing)), landing)
    except Exception as exc:  # noqa: BLE001 -- an unmeasurable reach is a typed refusal, never a record without it
        raise MeasuredRevRefused(f"the landing set's test reach could not be measured: {exc}") from exc
    if dropped_git:
        result["dropped_git_paths"] = dropped_git
    if filtered:
        result["filtered_head"] = sorted(filtered)
    if filtered_worktree:
        result["filtered_worktree"] = dict(sorted(filtered_worktree.items()))
    if split or unsettled:
        result["peer_hunks"] = {
            **{p: {"owner": e["owner"], "lines": e["lines"], "split": False} for p, e in unsettled.items()},
            **{p: {"owner": e["owner"], "lines": e["lines"], "split": True} for p, e in split.items()},
        }
    if unattributable:
        result["unattributable_hunks"] = dict(sorted(unattributable.items()))
    if overlay_sha:
        result["overlay_sha"] = overlay_sha
    if split:
        result["own_blobs"] = {p: e["blob"] for p, e in split.items()}
    if untouched:
        result["untouched_declared"] = sorted(untouched)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    # Trap: the record is pinned equal to the reply and the reply to `MEASURED_REV_KEYS`, so `touched` is its own file.
    touched_record_path(root, run_id).write_text(json.dumps(rels), encoding="utf-8", newline="\n")
    return result


@register_op(MEASURED_REV_OP)
def _handler(params: dict, repo_root: Path | None = None) -> Dict[str, Any]:
    """JSON-RPC "dispatch.measured_rev": params `run_id` (str) and optional `paths` (list[str]); replies
    the `MEASURED_REV_KEYS` dict, or `{error, refused: "measured-rev"}` on a refusal. Without `paths`
    the run manifest's `review_declared_paths` stand in. Absent `run_id`, a bad `paths`, or a manifest
    with no string list returns that refusal. Verify runs
    in the worktree, where the write set's blobs are the recorded ones by construction and
    `measured_rev_drift` backstops later change; no tree is exported."""
    run_id, paths = params.get("run_id"), params.get("paths")
    if not isinstance(run_id, str) or (paths is not None and (
        not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)
    )):
        return {"error": "params.run_id (str) is required and params.paths, when given, must be a list of str", "refused": "measured-rev"}
    try:
        # The op is "common_dir"-scoped, so IPC hands over the .git directory; measuring needs the worktree.
        if repo_root is not None:
            from coordinator_core.lifecycle import main_worktree_root

            repo_root = main_worktree_root(repo_root)
        if paths is None:
            paths = manifest_declared_paths(Path(repo_root) if repo_root is not None else Path.cwd(), run_id)
            if paths is None:
                return {
                    "error": f"params.paths is absent and the run manifest for {run_id} declares no review_declared_paths",
                    "refused": "measured-rev",
                }
        from coordinator_core.git.call_io_scope import call_io_scope
        from coordinator_core.git.git_state import index_read_cache_scope

        # Trap: without these scopes every measured path re-parses the whole .git/index (15.8 MB
        # on agent-klabauter) through _text_pin_checkin; a many-path run re-read it per path, per call.
        with call_io_scope(), index_read_cache_scope():
            return measured_rev(run_id, paths, repo_root)
    except (OSError, ValueError) as exc:
        return {"error": str(exc), "refused": "measured-rev"}


UNNAMED_CAUSE = "hash read returned nothing, cause not classified"


class MeasureUnavailable(OSError):
    """A recorded path exists but its worktree hash could not be read (a stalled or dropped
    `checkin_blob_sha`): unknown, not drift. `paths` lists them; `causes` names why per path
    (a path without one renders `UNNAMED_CAUSE`)."""

    def __init__(self, paths: Sequence[str], causes: Mapping[str, str] | None = None) -> None:
        self.paths = list(paths)
        self.causes = {p: (causes or {}).get(p) or UNNAMED_CAUSE for p in self.paths}
        super().__init__("worktree hash unavailable: " + self.detail())

    def detail(self) -> str:
        """`path (cause), ...` for every unavailable path."""
        return ", ".join(f"{p} ({self.causes[p]})" for p in self.paths)

    def reason(self) -> str:
        """The refusal reason every rendering site prints."""
        return "measure_unavailable: " + self.detail()


#: Caller-wait ceiling for the one re-read of a dropped hash; a read stalled past it is unavailable.
REREAD_DEADLINE_SECS = 0.3


#: Wider ceiling for the re-measure a test-leg failure triggers before a stale measurement is refused;
#: the reread and the diagnose of one path share it, so a stalled path waits at most this long.
REMEASURE_DEADLINE_SECS = 0.45


#: Total wait one drift measurement spends on re-reads and diagnoses across all its paths; a path
#: that finds it spent is unavailable with that cause, so N stalled paths never cost N waits.
MEASURE_TOTAL_BUDGET_SECS = 1.0


def _reread_bounded(root: Path, rel: str, deadline: float | None = None) -> str | None:
    """One more hash of `rel` under its own bounded key (the first read's key is stalled, so reusing it
    would answer None at once); None when the read stalls past `deadline` (default
    `REREAD_DEADLINE_SECS`) or cannot hash."""
    from coordinator_core.bounded_io import run_bounded

    return run_bounded(
        f"measured_rev_reread:{Path(root) / rel}",
        lambda: commit._checkin_blob_sha_read(root, rel),
        deadline=REREAD_DEADLINE_SECS if deadline is None else deadline,
        default=None,
    )


def _diagnose_bounded(
    root: Path, rel: str, deadline: float | None = None, reread_wait: float | None = None
) -> commit.BlobDiagnosis:
    """`commit.diagnose_checkin_blob` under its own bounded key; a stall past the deadline is itself the cause.
    `reread_wait` is the reread bound the stall cause names when `deadline` is only what that reread left."""
    from coordinator_core.bounded_io import run_bounded

    wait = REREAD_DEADLINE_SECS if deadline is None else deadline
    named = wait if reread_wait is None else reread_wait
    stalled = commit.BlobDiagnosis(
        None, f"read stalled past the {commit.CHECKIN_READ_DEADLINE_SECS}s and {named}s bounds"
    )
    return run_bounded(
        f"measured_rev_diagnose:{Path(root) / rel}",
        lambda: commit.diagnose_checkin_blob(root, rel),
        deadline=wait,
        default=stalled,
    )


def _is_clean_driver(exc: "commit.FilterUnsupported") -> bool:
    """True when `exc` is the refusal of a `filter.*.clean` driver."""
    return "filter.*.clean" in (getattr(exc, "shape", "") or "")


def _filter_refused(root: Path, rel: str) -> bool:
    """True when `rel` is a readable regular file whose in-process check-in is refused for a reason git resolves
    itself (a text/eol pin or CR bytes), not a clean driver."""
    try:
        path = Path(root) / rel
        if not path.is_file():
            return False
        commit._checkin_bytes(Path(root), rel, path.read_bytes())
    except commit.FilterUnsupported as exc:
        return not _is_clean_driver(exc)
    except OSError:
        return False
    return False


def _git_blob_sha(root: Path, rel: str) -> str | None:
    """The blob sha git itself computes for `rel` (`git hash-object`, no object written); None when git cannot."""
    from coordinator_core.git.run import run_git

    result = run_git(["hash-object", "--", rel], cwd=str(root))
    out = result.stdout.strip() if result.returncode == 0 else ""
    return out if len(out) == 40 else None


def _other_run_path(rel: str, own_run: str) -> bool:
    """True when `rel` sits under a predecessor run's `state/warp/<run>/` dir, not this run's: that run's
    files are evicted or parked, so an unhashable one is absent, not a failed measurement of this run."""
    parts = rel.replace("\\", "/").split("/")
    return len(parts) > 3 and parts[0] == "state" and parts[1] == "warp" and parts[2] != own_run


def measured_rev_drift(run_dir: Path, repo_root: Path, reread_deadline: float | None = None) -> list[str]:
    """Recorded paths whose worktree blob no longer matches the record, plus each `removed` path
    that exists again. `[]` when `run_dir` holds no record. Spawns nothing and never runs a filter: a
    `filtered_head` path is rechecked in-process against worktree, index and HEAD
    (`_clean_filtered_head_blobs`), a `filtered_worktree` path by its raw worktree bytes against the
    recorded raw sha, every other path by worktree hash. A None bounded read of a path
    that still exists is re-read once under a second bound (a dropped deadline is never an answer); only a path that read also
    cannot hash or stalls on raises `MeasureUnavailable` (an OSError, so fail-closed callers stay safe). A
    path gone from the worktree is drift. Raises OSError/ValueError on an unreadable or malformed record; callers fail closed."""
    record = Path(run_dir) / MEASURED_REV_RECORD
    if not record.is_file():
        return []
    data = json.loads(record.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{record} does not hold a measured-rev record object")
    root = Path(repo_root)
    blobs = data.get("blobs") or {}
    drifted: list[str] = []
    unavailable: list[str] = []
    causes: dict[str, str] = {}
    per_wait = REREAD_DEADLINE_SECS if reread_deadline is None else reread_deadline
    spent = 0.0
    filtered = {
        p: blobs[p] for p in data.get("filtered_head") or []
        if p in blobs and checkin_attrs.clean_filter_may_apply(root, p)
    }
    filtered_worktree = data.get("filtered_worktree") or {}
    if not isinstance(filtered_worktree, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in filtered_worktree.items()
    ):
        raise ValueError(f"{record} filtered_worktree is not a path-to-sha object")
    clean_filtered = _clean_filtered_head_blobs(root, filtered) if filtered else set()
    for p, sha in blobs.items():
        if p in filtered_worktree:
            try:
                raw = (root / p).read_bytes()
            except FileNotFoundError:
                drifted.append(p)
                continue
            except OSError as exc:
                unavailable.append(p)
                causes[p] = f"{type(exc).__name__}: {exc}"
                continue
            if _blob_sha(raw) != filtered_worktree[p]:
                drifted.append(p)
            continue
        if p in filtered:
            if p not in clean_filtered:
                drifted.append(p)
            continue
        got = commit.checkin_blob_sha(root, p)
        if got is None and _other_run_path(p, Path(run_dir).name):
            continue
        if got is None and os.path.lexists(root / p):
            if spent >= MEASURE_TOTAL_BUDGET_SECS:
                unavailable.append(p)
                causes[p] = f"re-read budget of {MEASURE_TOTAL_BUDGET_SECS}s spent on earlier paths"
                continue
            wait = min(per_wait, MEASURE_TOTAL_BUDGET_SECS - spent)
            began = time.monotonic()
            got = _reread_bounded(root, p, wait)
            if got is None and os.path.lexists(root / p):
                diag = _diagnose_bounded(root, p, max(wait - (time.monotonic() - began), 0.0), wait)
                spent += time.monotonic() - began
                if diag.alt_shas:
                    # The index that decides raw vs LF-folded is unreadable: either candidate matching the
                    # record means the bytes are the measured ones; neither means they changed.
                    if sha not in diag.alt_shas:
                        drifted.append(p)
                    continue
                if diag.sha is None:
                    got = _git_blob_sha(root, p) if _filter_refused(root, p) else None
                    if got is None:
                        unavailable.append(p)
                        causes[p] = diag.cause
                        continue
                else:
                    got = diag.sha
        if got != sha:
            drifted.append(p)
    if unavailable:
        raise MeasureUnavailable(unavailable, causes)
    drifted.extend(p for p in data.get("removed") or [] if (root / p).exists())
    return drifted


def foreign_drift(
    run_dir: Path, repo_root: Path, *, session_id: str | None = None, own_hashes: Any = None,
    reread_deadline: float | None = None,
) -> list[str]:
    """`measured_rev_drift` minus what the run itself explains: a path whose bytes are the run's own
    last recorded write (`drift_attribution.classify`; `own_hashes` adds `{path: [sha256]}` the caller
    read from the review agents' ledgers) is re-measured at those bytes, and a path outside the stage
    manifest's declared writes and the in-run widened paths that the run did not write is an
    outside edit, withheld rather than refused. What is left is foreign. With no declared writes on
    record nothing is outside them. Hash-only; same raises as `measured_rev_drift`."""
    drifted = measured_rev_drift(run_dir, repo_root, reread_deadline)
    if not drifted:
        return []
    from coordinator_core.ops.dispatch_emit import drift_attribution, land_run
    from coordinator_core.ops.dispatch_emit.in_run_widen import widened_paths

    run_dir = Path(run_dir)
    declared = [*land_run._manifest_declared(run_dir / "manifest.json")[0], *widened_paths(run_dir)]
    split = drift_attribution.classify(
        Path(repo_root), run_dir, drifted, declared, session_id=session_id, own_hashes=own_hashes,
    )
    foreign = split[drift_attribution.FOREIGN]
    return foreign if declared else [*foreign, *split[drift_attribution.OUTSIDE_DECLARED]]


LIVE_OVERLAP_MARKER = "; live-run overlap: "
_OVERLAP_ENTRY_SEP = "; "
_OVERLAP_WRITTEN_BY = " written by live run "


def live_overlap(run_dir: Path, repo_root: Path, paths: Sequence[str]) -> Dict[str, list[str]]:
    """`{path: [peer run ids]}` of live peer runs (not `run_dir`'s) whose footprint overlaps `paths`; `{}` on none or a failed read."""
    try:
        from coordinator_core.ops.dispatch_emit import live_run_writes

        footprints = live_run_writes.live_footprints(repo_root, exclude_run_id=Path(run_dir).name)
        found: Dict[str, list[str]] = {}
        for path in paths:
            runs = sorted(live_run_writes.overlaps([path], footprints))
            if runs:
                found[path] = runs
        return found
    except Exception:  # noqa: BLE001
        return {}


def with_live_overlap(reason: str, overlap: Mapping[str, Sequence[str]]) -> str:
    """`reason` plus a `LIVE_OVERLAP_MARKER` clause naming each path and its peer runs; unchanged when `overlap` is empty."""
    if not overlap:
        return reason
    return reason + LIVE_OVERLAP_MARKER + _OVERLAP_ENTRY_SEP.join(
        f"{p}{_OVERLAP_WRITTEN_BY}{', '.join(runs)}" for p, runs in overlap.items()
    )


def parse_live_overlap(reason: str) -> Dict[str, list[str]]:
    """The `{path: [peer run ids]}` a `with_live_overlap` clause in `reason` names; `{}` when it has none."""
    _, marker, tail = reason.partition(LIVE_OVERLAP_MARKER)
    found: Dict[str, list[str]] = {}
    for entry in tail.split(_OVERLAP_ENTRY_SEP) if marker else ():
        path, sep, runs = entry.partition(_OVERLAP_WRITTEN_BY)
        if sep and path and runs:
            found[path] = runs.split(", ")
    return found


def remeasure_reason(run_dir: Path, repo_root: Path) -> str | None:
    """Fresh foreign-drift measurement under the wider `REMEASURE_DEADLINE_SECS` reread bound, for a
    stale `measure_unavailable` / `measured-rev-drift` reason the test leg's failure would otherwise
    refuse. None when the paths now measure clean; else the surviving reason (`measure_unavailable: ...`,
    `measured-rev-drift: ...` or `measured-rev-record-unreadable`). In-process hashing, no spawn."""
    try:
        drifted = foreign_drift(run_dir, repo_root, reread_deadline=REMEASURE_DEADLINE_SECS)
    except MeasureUnavailable as exc:
        return with_live_overlap(exc.reason(), live_overlap(run_dir, repo_root, exc.paths))
    except (OSError, ValueError):
        return "measured-rev-record-unreadable"
    return "measured-rev-drift: " + ", ".join(drifted) if drifted else None
