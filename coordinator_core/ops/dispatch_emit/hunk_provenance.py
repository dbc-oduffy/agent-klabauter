"""Hunk provenance: does every hunk a landing commits for a declared path trace to this run?

`unproduced_hunks` compares the to-be-committed blob (worktree in checkin form) with HEAD and
keeps a hunk only when this run produced it: the blob equals a `kept.json` fingerprint, or the
hunk lies inside the run's `write_baseline`-to-committed delta, or a `kept.json` blob of the run
carries the hunk. A hunk already in the baseline otherwise
has no producing row. Zero spawn; unknown (unreadable baseline, coarse delta) holds.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit.own_hunk_stage import OwnHunkRefused

FOREIGN_HUNK_UNPRODUCED = "foreign-hunk-unproduced"
UNATTRIBUTABLE_LINES = "all (provenance unreadable)"
UNKNOWN_OWNER = "unknown"
FOREIGN_OWNER_UNDETERMINED = "foreign-owner-undetermined"
NO_BASELINE_OWNER = "no-write-baseline"


def is_no_baseline_detail(detail: str) -> bool:
    """True when a `foreign-hunk-settled` provenance detail names `NO_BASELINE_OWNER`; the detail text
    is built at the emit site in `terminal_commit_refusals` as `... belong to run {owner} (not live)...`."""
    return f"run {NO_BASELINE_OWNER} " in (detail or "")


class NoWriteBaseline(ValueError):
    """The run has no write_baseline for a dirty path it neither declared nor produced; carries the
    HEAD blob sha (None when the path is absent from HEAD) so a caller can land HEAD for it."""

    def __init__(self, head_sha: Optional[str]) -> None:
        super().__init__("run has no write_baseline for the path")
        self.head_sha = head_sha


class RunInvariants:
    """What a run owns, declares and baselined: read once per instance, on first use, however many
    paths ask. A read that raised re-raises the same error on every later ask, so a per-path
    caller keeps its per-path failure semantics. Scoped to one landing by the caller; never cached
    across landings."""

    def __init__(self, root: Path, run_id: str) -> None:
        self.root = Path(root)
        self.run_id = run_id
        self._memo: dict = {}

    def _once(self, key: object, fn):
        if key not in self._memo:
            try:
                self._memo[key] = (True, fn())
            except Exception as exc:  # noqa: BLE001 -- replayed to every asker
                self._memo[key] = (False, exc)
        ok, value = self._memo[key]
        if not ok:
            raise value
        return value

    def own_artifacts(self):
        from coordinator_core.ops.dispatch_emit import run_artifact_ownership

        return self._once("own", lambda: run_artifact_ownership.own_artifact_paths(self.root, self.run_id))

    def manifest(self) -> dict:
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

        return self._once("manifest", lambda: hha._manifest(self.root, self.run_id))

    def baseline(self) -> Optional[dict]:
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

        def build():
            with hha.pinned_manifest(self.root, self.run_id, self.manifest()):
                return hha._baseline(self.root, self.run_id)

        return self._once("baseline", build)

    def foreign_at_baseline(self) -> dict:
        """`{path: blob sha}` the first stage found dirty against HEAD (manifest `foreign_at_baseline`), less the bytes
        the run's own chain recorded writing (`write_baseline.chain_recorded`)."""
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

        def build() -> dict:
            raw = self.manifest().get("foreign_at_baseline")
            found = {
                hha._norm(p): s for p, s in (raw.items() if isinstance(raw, dict) else ())
                if isinstance(p, str) and isinstance(s, str)
            }
            if not found:
                return found
            from coordinator_core.ops.dispatch_emit import write_baseline
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            own = write_baseline.chain_recorded(self.root, record_dir(self.root, self.run_id), found)
            return {p: s for p, s in found.items() if p not in own}

        return self._once("foreign", build)

    def declared(self) -> frozenset:
        """Normalised manifest `rows[].writes` paths."""
        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

        def build():
            rows = self.manifest().get("rows")
            return frozenset(
                hha._norm(w)
                for row in (rows if isinstance(rows, list) else ())
                for w in ((row.get("writes") if isinstance(row, dict) else None) or ())
                if isinstance(w, str)
            )

        return self._once("declared", build)

    def kept(self, run: Optional[str] = None) -> dict:
        """`kept_work.kept_fingerprints` of `run` (default this run), read once per run."""
        from coordinator_core.ops.dispatch_emit import kept_work
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        target = run or self.run_id
        return self._once(("kept", target), lambda: kept_work.kept_fingerprints(record_dir(self.root, target)))

    def predecessors(self) -> tuple:
        """Earlier runs of this run's lineage: those bound to its sizing, plus `run_lineage.lineage_kin`
        (the `resumed_from` chain, earlier-sizing runs, an unbound first-fire ask). Empty when unreadable."""

        def build() -> tuple:
            out: dict = {}
            try:
                out.update(dict.fromkeys(self.own_artifacts().predecessors))
            except Exception:  # noqa: BLE001 -- unreadable lineage names no predecessor
                pass
            try:
                from coordinator_core.ops.dispatch_emit.run_lineage import lineage_kin

                out.update(dict.fromkeys(lineage_kin(self.root, self.run_id)))
            except Exception:  # noqa: BLE001
                pass
            return tuple(out)

        return self._once("predecessors", build)

    def own_kept(self) -> dict:
        """`kept(path)` blobs of this run and its same-sizing predecessors: the bytes a predecessor fire
        wrote are this run's work. A predecessor whose kept record cannot be read contributes nothing."""

        def build() -> dict:
            out: dict = {k: set(v) for k, v in self.kept().items()}
            for pred in self.predecessors():
                try:
                    for rel, blobs in self.kept(pred).items():
                        out.setdefault(rel, set()).update(blobs)
                except Exception:  # noqa: BLE001 -- unreadable evidence is none
                    continue
            return {k: frozenset(v) for k, v in out.items()}

        return self._once("own_kept", build)

    def predecessor_withheld_prints(self) -> dict:
        """`{path: frozenset(blob ids)}`: the bytes each same-sizing predecessor left withheld at its halt
        (halt-record-only, run-dirt-uncommitted), from its halt-withheld index entry, else its record-dir
        `withheld-prints.json`. Those hunks have no kept record yet are this run's work. A different
        sizing's run is never read; an unreadable predecessor contributes nothing."""

        def build() -> dict:
            import json
            from pathlib import PurePosixPath

            from coordinator_core.ops.dispatch_emit import halted_withheld_index as hwi
            from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

            def norm(rel: str) -> str:
                posix = PurePosixPath(rel.replace("\\", "/")).as_posix()
                return posix[2:] if posix.startswith("./") else posix

            def record_prints(pred: str) -> dict:
                try:
                    data = json.loads((record_dir(self.root, pred) / "withheld-prints.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return {}
                return data if isinstance(data, dict) else {}

            out: dict = {}
            for pred in self.own_artifacts().predecessors:
                try:
                    entry = hwi.run_entry(self.root, pred)
                    prints = entry.prints if entry is not None and entry.prints else record_prints(pred)
                    for rel, blob in prints.items():
                        if isinstance(rel, str) and isinstance(blob, str) and blob:
                            out.setdefault(norm(rel), set()).add(blob)
                except Exception:  # noqa: BLE001 -- unreadable evidence is none
                    continue
            return {k: frozenset(v) for k, v in out.items()}

        return self._once("predecessor_withheld", build)

    def predecessor_own_delta_blobs(self) -> dict:
        """`{path: frozenset(blob ids)}` from each same-sizing predecessor's `withheld-own-delta.json`
        (HEAD plus only that run's change). An unreadable record contributes nothing."""

        def build() -> dict:
            out: dict = {}
            for pred in self.own_artifacts().predecessors:
                try:
                    for rel, blob in recorded_own_delta(self.root, pred).items():
                        out.setdefault(rel, set()).add(blob)
                except Exception:  # noqa: BLE001 -- unreadable evidence is none
                    continue
            return {k: frozenset(v) for k, v in out.items()}

        return self._once("predecessor_own_delta", build)

    def predecessor_touched(self) -> frozenset:
        """Paths a same-sizing predecessor's `measured-touched.json` names: it measured them as its own."""

        def build() -> frozenset:
            from coordinator_core.ops.dispatch_emit import measured_rev

            out: set = set()
            for pred in self.own_artifacts().predecessors:
                try:
                    out.update(str(p).replace("\\", "/") for p in measured_rev.touched_paths(self.root, pred))
                except Exception:  # noqa: BLE001 -- unreadable evidence is none
                    continue
            return frozenset(out)

        return self._once("predecessor_touched", build)

    def own_touched(self) -> frozenset:
        """Paths this run's own `measured-touched.json` names (its last measurement); empty when unreadable."""

        def build() -> frozenset:
            from coordinator_core.ops.dispatch_emit import measured_rev

            try:
                return frozenset(str(p).replace("\\", "/") for p in measured_rev.touched_paths(self.root, self.run_id))
            except Exception:  # noqa: BLE001 -- unreadable evidence is none
                return frozenset()

        return self._once("own_touched", build)


def recorded_own_delta(root: Path, run_id: str) -> dict:
    """`{posix path: blob sha}` from `run_id`'s `withheld-own-delta.json` (HEAD plus only that run's
    change). Empty when the record is absent or unreadable; never raises."""
    try:
        import json
        from pathlib import PurePosixPath

        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

        doc = json.loads((record_dir(Path(root), run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
        out: dict = {}
        for rel, entry in (doc.get("paths") or {}).items():
            blob = entry.get("blob") if isinstance(entry, dict) else None
            if isinstance(rel, str) and isinstance(blob, str) and blob:
                out[PurePosixPath(rel.replace("\\", "/")).as_posix()] = blob
        return out
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return {}


def recorded_overlay_blobs(root: Path, run_id: str) -> dict:
    """`{posix path: blob sha}` the run's `measured-rev.json` records as its own. A `peer_hunks` path takes the
    blob of `overlay_sha`'s tree (the whole-worktree `blobs` entry carries the peer's hunks) and is omitted
    when that entry is unreadable; `removed` paths are omitted. Empty when the record is absent or
    unreadable; never raises."""
    try:
        import json
        from pathlib import PurePosixPath

        from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

        doc = json.loads(measured_rev_record_path(Path(root), run_id).read_text(encoding="utf-8"))

        def norm(rel: str) -> str:
            return PurePosixPath(rel.replace("\\", "/")).as_posix()

        removed = {norm(p) for p in doc.get("removed") or [] if isinstance(p, str)}
        peer = {norm(p) for p in (doc.get("peer_hunks") or {}) if isinstance(p, str)}
        overlay = doc.get("overlay_sha")
        in_overlay: dict = {}
        if peer and isinstance(overlay, str) and overlay:
            from coordinator_core.ops.dispatch_emit import landing_halted_view

            entries = landing_halted_view.tree_entries(Path(root), overlay, sorted(peer)) or {}
            in_overlay = {p: e[1] for p, e in entries.items()}
        out: dict = {}
        for rel, blob in (doc.get("blobs") or {}).items():
            if not (isinstance(rel, str) and isinstance(blob, str) and blob):
                continue
            key = norm(rel)
            if key in removed:
                continue
            if key in peer:
                blob = in_overlay.get(key)
                if not blob:
                    continue
            out[key] = blob
        return out
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return {}


def recorded_unlandable(root: Path, run_id: str) -> list:
    """The posix paths `run_id`'s `withheld-own-delta.json` lists under `unlandable` (no blob was nameable
    when the halt recorded them). Empty when the record is absent or unreadable; never raises."""
    try:
        import json
        from pathlib import PurePosixPath

        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

        doc = json.loads((record_dir(Path(root), run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
        return [
            PurePosixPath(rel.replace("\\", "/")).as_posix()
            for rel in (doc.get("unlandable") or []) if isinstance(rel, str) and rel
        ]
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return []


def carried_predecessors(root: Path, run_id: str) -> list:
    """The `resumed_from` predecessors of `run_id` (nearest first; the `CARRIED_HOP_CAP` bound is enforced by `landing_integrity._resumed_chain`) whose halt marker
    reads `halted` or `superseded` and that never landed: runs whose own writes may sit unlanded in the tree. A
    predecessor with no marker, a landed one, or an unreadable one is skipped (the last with an advisory); never raises."""
    try:
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import closure_recovery, halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

        out: list = []
        for pred in _resumed_chain(Path(root), run_id):
            if not safe_id(pred):
                continue
            try:
                marker = halted_run.read_strict(record_dir(Path(root), pred))
            except (OSError, ValueError) as exc:
                print(f"[carried-delta] advisory: predecessor {pred} halt marker not read ({type(exc).__name__}: {exc}); skipped", file=sys.stderr)
                continue
            if not marker or marker.get("status") not in (halted_run.STATUS_HALTED, halted_run.STATUS_SUPERSEDED):
                continue
            if closure_recovery.run_landed_sha(Path(root), pred) is not None:
                continue
            out.append(pred)
        return out
    except Exception as exc:  # noqa: BLE001 -- an unreadable chain carries nothing
        print(f"[carried-delta] advisory: predecessor chain not read ({type(exc).__name__}: {exc}); none carried", file=sys.stderr)
        return []


def chain_recorded_own_delta(root: Path, run_id: str) -> dict:
    """`recorded_own_delta` of `run_id` over the delta of each carried predecessor (`carried_predecessors`); the
    run's own record wins. The commit pathset's own-delta read; `recorded_own_delta` itself stays per-run. Never raises."""
    out: dict = {}
    for name in (run_id, *carried_predecessors(root, run_id)):
        for rel, blob in recorded_own_delta(root, name).items():
            out.setdefault(rel, blob)
    return out


def delta_attributed(root: Path, owner: str, path: str) -> Optional[tuple]:
    """`(blob, lines)` for `path` when `owner`'s recorded own delta names it and every block of that delta
    (HEAD against the delta blob) appears as a worktree hunk: `lines` the owner's worktree-side spans,
    `blob` the sha of HEAD plus every worktree hunk outside the owner's delta. None when no delta is
    recorded for the path, a block is not found whole in the worktree, or any read fails; never raises."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import kept_work, own_hunk_candidate

        delta_blob = recorded_own_delta(root, owner).get(path)
        if not delta_blob:
            return None
        common = resolve_git_common_dir(root)
        entry = _head_blob_sha(root, path)
        head_obj = git_objects.read_object(common, entry) if entry else None
        delta_obj = git_objects.read_object(common, delta_blob)
        form = kept_work.checkin_form(root, path, (root / path).read_bytes())
        delta_form = kept_work.checkin_form(root, path, delta_obj[1]) if delta_obj is not None else None
        if head_obj is None or head_obj[0] != "blob" or form is None or delta_form is None:
            return None
        head = head_obj[1].splitlines(keepends=True)
        delta = delta_form.splitlines(keepends=True)
        theirs = {
            (tuple(head[i1:i2]), tuple(delta[j1:j2]))
            for _tag, i1, i2, j1, j2 in own_hunk_candidate.split_opcodes(head, delta)
        }
        if not theirs:
            return None
        committed = form.splitlines(keepends=True)
        own: list = []
        ranges: list = []
        found: set = set()
        for _tag, i1, i2, j1, j2 in _hunk_ops(head, committed):
            block = (tuple(head[i1:i2]), tuple(committed[j1:j2]))
            if block in theirs:
                found.add(block)
                ranges.append(f"{j1 + 1}-{j2}" if j2 > j1 + 1 else str(j1 + 1))
            else:
                own.append((i1, i2, j1, j2))
        if found != theirs:
            return None
        return _settled_blob(Path(root), path, head_obj[1], own), _line_spans(", ".join(ranges))
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return None


_ACTIVE: ContextVar[Optional[RunInvariants]] = ContextVar("hunk_provenance_invariants", default=None)
# `_peer_split`'s batch: `paths` it classifies; `holds` / `halted` the one lazy `co_declared_peer_holds` /
# `foreign_halted_withheld` answer over all of them (each rebuilds the unlanded-run list per call).
_OWNER_BATCH: ContextVar[Optional[dict]] = ContextVar("hunk_provenance_owner_batch", default=None)


def run_invariants(root: Path, run_id: str) -> RunInvariants:
    """A fresh `RunInvariants` for `run_id`; pass it as `invariants=` or open `invariants_scope`."""
    return RunInvariants(root, run_id)


@contextmanager
def invariants_scope(root: Path, run_id: str, invariants: Optional[RunInvariants] = None) -> Iterator[RunInvariants]:
    """Within the block every provenance helper for `run_id` under `root` shares one `RunInvariants`
    (the one given, else the enclosing scope's, else a new one)."""
    inv = invariants or _active(root, run_id) or RunInvariants(root, run_id)
    token = _ACTIVE.set(inv)
    try:
        yield inv
    finally:
        _ACTIVE.reset(token)


def _active(root: Path, run_id: str) -> Optional[RunInvariants]:
    inv = _ACTIVE.get()
    return inv if inv is not None and inv.run_id == run_id and inv.root == Path(root) else None


def _inv(root: Path, run_id: str) -> RunInvariants:
    """The enclosing scope's invariants for this run, else a one-shot instance (no sharing)."""
    return _active(root, run_id) or RunInvariants(root, run_id)


def unproduced_hunks(
    root: Path,
    run_id: str,
    paths: Sequence[str],
    *,
    own_plan: Optional[str],
    advisories: Optional[list] = None,
    settled: Optional[dict] = None,
    invariants: Optional[RunInvariants] = None,
) -> list:
    """`[landing_integrity.Finding(path, FOREIGN_HUNK_UNPRODUCED, detail)]` per path whose committed
    blob holds a hunk no row of `run_id` produced; the detail names the probable owner (first
    co-declaring sibling run, else the halted run withholding the path, else `unknown`). Paths with
    no change against HEAD yield nothing. With `settled` given, a path whose every co-declared owner
    is not live (`_non_live`), or whose owner is a halted holder or unknown (the run did not produce
    those lines), yields no finding: `settled[path] = {"blob", "owner", "lines"}` carries the sha of
    HEAD plus only the run's own hunks (the foreign ones stay dirty in the worktree), the owner it
    names (`UNKNOWN_OWNER` when none) and the foreign lines. A tracked path the run
    has no write_baseline blob or kept fingerprint for, declared or not, settles to its HEAD blob with
    owner `NO_BASELINE_OWNER`: excluded from the landing, left dirty.
    Never raises: a read failure is a finding, except on a path the run's own record produced
    (its write_baseline names it, or it is a run-own artifact): there the unattributable read is
    appended to `advisories` as `{"path", "detail"}` and yields no finding. DR-467: a path the run
    neither baselined nor declared in its manifest rows stays a finding when HEAD holds no blob for it
    (a tracked path settles, per above). Trap: a peer write
    landing after this run's stage inside the run's own delta span is indistinguishable here.
    `invariants` (see `run_invariants`) is shared across calls of one landing; absent, the enclosing
    `invariants_scope` or a per-call instance serves."""
    with invariants_scope(root, run_id, invariants):
        return _unproduced_hunks(root, run_id, paths, own_plan, advisories, settled)


def _unproduced_hunks(
    root: Path, run_id: str, paths: Sequence[str], own_plan: Optional[str],
    advisories: Optional[list], settled: Optional[dict],
) -> list:
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import Finding

    out: list = []
    for raw in paths:
        path = str(raw or "").replace("\\", "/")
        if not path:
            continue
        try:
            bad, own, head_bytes = _unproduced(Path(root), run_id, path)
        except Exception as exc:  # noqa: BLE001 -- unknown holds
            journaled = _journaled_attribution(Path(root), run_id, path) if settled is not None else None
            if journaled is not None:
                owner = _halted_holder(Path(root), run_id, own_plan, path) or (
                    NO_BASELINE_OWNER if isinstance(exc, NoWriteBaseline) else UNKNOWN_OWNER
                )
                settled[path] = {"blob": journaled["blob"], "owner": owner, "lines": journaled["unattributable"]}
                continue
            if isinstance(exc, NoWriteBaseline) and settled is not None and exc.head_sha:
                settled[path] = {"blob": exc.head_sha, "owner": NO_BASELINE_OWNER, "lines": ""}
                continue
            detail = f"provenance unreadable: {type(exc).__name__}: {exc}"
            if advisories is not None and _run_produced(Path(root), run_id, path):
                holder = _halted_holder(Path(root), run_id, own_plan, path)
                if holder is not None and not _may_name_owner(Path(root), holder, path):
                    holder = None
                if holder is None:
                    advisories.append({"path": path, "detail": detail})
                    continue
                head_sha = _head_blob_sha(Path(root), path) if settled is not None else None
                attributed = delta_attributed(Path(root), holder, path) if head_sha else None
                if attributed is not None:
                    settled[path] = {"blob": attributed[0], "owner": holder, "lines": attributed[1]}
                elif head_sha:
                    settled[path] = {"blob": head_sha, "owner": holder, "lines": UNATTRIBUTABLE_LINES}
                else:
                    out.append(Finding(path, FOREIGN_HUNK_UNPRODUCED, f"{detail}; run {holder} withholds the path"))
            else:
                out.append(Finding(path, FOREIGN_HUNK_UNPRODUCED, detail))
            continue
        if bad:
            journaled = _journaled_attribution(Path(root), run_id, path)
            if journaled is not None and not journaled["unattributable"]:
                if settled is not None:
                    settled[path] = {"blob": journaled["blob"], "owner": UNKNOWN_OWNER, "lines": ""}
                continue
            owners = _owners(Path(root), run_id, path, own_plan)
            holder = None if owners else _halted_holder(Path(root), run_id, own_plan, path) or _resumed_holder(Path(root), run_id, path)
            owner = owners[0] if owners else holder or UNKNOWN_OWNER
            if settled is not None and head_bytes is not None and (
                all(_non_live(Path(root), o) for o in owners) if owners else True
            ):
                try:
                    blob = _settled_blob(Path(root), path, head_bytes, own)
                except Exception:  # noqa: BLE001 -- an unsettleable path keeps the finding
                    blob = None
                if blob is not None:
                    settled[path] = {"blob": blob, "owner": owner, "lines": bad}
                    continue
            out.append(Finding(
                path,
                FOREIGN_HUNK_UNPRODUCED,
                f"committed lines {bad} were not produced by run {run_id}; probable owner {owner}",
            ))
    return out


def _journaled_attribution(root: Path, run_id: str, path: str) -> Optional[dict]:
    """`attribute_run_hunks` for `path` when the run's own-edits journal produced at least one of its hunks,
    else None: a journaled own hunk is never foreign, whatever else shares the file. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import own_edit_journal
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if path not in own_edit_journal.entries(record_dir(root, run_id)):
            return None
        got = attribute_run_hunks(root, run_id, path)
        return got if got is not None and got["own"] else None
    except Exception as exc:  # noqa: BLE001 -- unreadable journal attributes nothing
        print(f"[own-hunks] advisory: own-edits journal of {run_id} not read for {path} ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def _own_delta_once(root: Path, owner: str) -> dict:
    """`recorded_own_delta` read once per `call_io_scope` per owner: attribution asks it for every path of one
    review. Trap: the returned dict is shared, so a caller never mutates it."""
    from coordinator_core.git import call_io_scope

    return call_io_scope.memo("owner-own-delta", f"{root}\0{owner}", lambda: recorded_own_delta(root, owner))


def _owner_landed(root: Path, owner: str) -> bool:
    """`owner` recorded landed (halt marker or sibling status): its work is in a commit, never a live hunk's owner.
    False when the record cannot be read; never raises."""
    try:
        from coordinator_core.git import call_io_scope
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import closure_recovery

        return call_io_scope.memo(
            "owner-landed", f"{root}\0{owner}",
            lambda: warp_run_deliverable._landed(root, owner) or closure_recovery.run_landed_sha(root, owner) is not None,
        )
    except Exception:  # noqa: BLE001 -- unreadable landing record is not landed
        return False


def _owner_records_deny(root: Path, owner: str, path: str) -> bool:
    """`owner` left readable write records (own-edits journal, write prints or kept blobs) and none names
    `path`. False when no such record exists or any read fails (no evidence is not a denial); never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import kept_work, own_edit_journal, run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rdir = record_dir(root, owner)
        key = str(path).replace("\\", "/")
        evidence = False
        if own_edit_journal.journal_path(rdir).exists():
            evidence = True
            if key in own_edit_journal.entries(rdir):
                return False
        prints = run_write_prints.read(root, owner)
        if prints is not None:
            evidence = True
            if key in prints:
                return False
        if (rdir / kept_work.KEPT_FILE).exists():
            evidence = True
            if key in kept_work.kept_fingerprints(rdir):
                return False
        if not evidence:
            return False
        return key not in _own_delta_once(root, owner)
    except Exception:  # noqa: BLE001 -- an unreadable record denies nothing
        return False


def _delta_in_head(root: Path, owner: str, path: str) -> bool:
    """`owner`'s recorded own delta for `path` is the blob HEAD already holds: its change is committed.
    False when no delta is recorded or any read fails; never raises."""
    try:
        blob = _own_delta_once(root, owner).get(path)
        return bool(blob) and blob == _head_blob_sha(root, path)
    except Exception:  # noqa: BLE001 -- unreadable evidence is not in HEAD
        return False


def _co_owner_live(root: Path, owner: str, path: str) -> bool:
    """`owner` can still hold hunks of `path` in the worktree: it has not landed and its recorded delta for
    `path` is not already in HEAD."""
    return not _owner_landed(root, owner) and not _delta_in_head(root, owner, path)


def _may_name_owner(root: Path, owner: str, path: str) -> bool:
    """`owner` may be named the owner of `path`'s unreadable-provenance hunks: it still co-owns `path` and its
    own records do not show it never wrote `path`. Otherwise the path stays unattributed."""
    return _co_owner_live(root, owner, path) and not _owner_records_deny(root, owner, path)


def _halted_holder(root: Path, run_id: str, own_plan: Optional[str], path: str) -> Optional[str]:
    """The halted peer run that still withholds `path`, else None (also None when the hold cannot be read)."""
    try:
        from coordinator_core.ops.dispatch_emit import land_run

        batch = _OWNER_BATCH.get()
        if batch is not None and path in batch["paths"]:
            if batch["halted"] is None:
                batch["halted"] = {}  # a failed scan stays answered: one failure, not one per path
                batch["halted"] = land_run.foreign_halted_withheld(root, run_id, own_plan, sorted(batch["paths"]))
            holder = batch["halted"].get(path)
        else:
            holder = land_run.foreign_halted_withheld(root, run_id, own_plan, [path]).get(path)
        if holder in (None, land_run.UNREADABLE_HALT_RECORD) or not _co_owner_live(root, str(holder), path):
            return None
        return str(holder)
    except Exception:  # noqa: BLE001 -- an unreadable hold is no named holder
        return None


def _head_blob_sha(root: Path, path: str) -> Optional[str]:
    from coordinator_core.git.git_state import head_blobs

    entry = head_blobs(root, [path]).get(path)
    return entry[1] if entry is not None else None


def peer_hunks_present(root: Path, holder: str, path: str) -> bool:
    """True when a hunk of `holder`'s kept blobs for `path` (its text against HEAD) is in the worktree
    file, or the evidence cannot be read. A run with no kept blob for `path` leaves no evidence: False."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.ops.dispatch_emit import kept_work
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        blobs = kept_work.kept_fingerprints(record_dir(root, holder)).get(path)
        if not blobs:
            return False
        common = resolve_git_common_dir(root)
        form = kept_work.checkin_form(root, path, (root / path).read_bytes())
        entry = _head_blob_sha(root, path)
        head_obj = git_objects.read_object(common, entry) if entry else None
        if form is None or (entry and head_obj is None):
            return True
        work = form.splitlines(keepends=True)
        head = head_obj[1].splitlines(keepends=True) if head_obj else []
        for removed, added in _kept_blocks(root, common, path, head, blobs):
            if added and _occurrences(work, list(added)) > _occurrences(head, list(added)):
                return True
            if not added and removed and _occurrences(work, list(removed)) < _occurrences(head, list(removed)):
                return True
        return False
    except Exception:  # noqa: BLE001 -- unreadable evidence holds
        return True


def _kept_blocks(root: Path, common: Path, path: str, head: list, blobs: Sequence[str]) -> set:
    """`{(removed, added)}` line-tuple blocks of each kept blob in `blobs` against `head`, in checkin
    form. A blob that cannot be read or lifted contributes nothing."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import kept_work

    out: set = set()
    for blob in blobs:
        obj = git_objects.read_object(common, blob)
        lifted = kept_work.checkin_form(root, path, obj[1]) if obj is not None else None
        if lifted is None:
            continue
        kept = lifted.splitlines(keepends=True)
        for _tag, i1, i2, j1, j2 in _hunk_ops(head, kept):
            out.add((tuple(head[i1:i2]), tuple(kept[j1:j2])))
    return out


def _own_hunk_evidence(root: Path, common: Path, run_id: str, path: str, head: list) -> set:
    """Blocks of `run_id` for `path` from its kept blobs and its same-sizing predecessors' withheld prints
    and withheld-own-delta blobs. Never raises: unreadable evidence is empty."""
    try:
        inv = _inv(root, run_id)
        delta = recorded_own_delta(root, run_id).get(path)
        # a kept blob is the staged worktree image, peer hunks included: a recorded own delta replaces it
        kept = {delta} if delta else set(inv.own_kept().get(path, ()))
        blobs = (
            kept
            | set(inv.predecessor_withheld_prints().get(path, ()))
            | set(inv.predecessor_own_delta_blobs().get(path, ()))
        )
        return _kept_blocks(root, common, path, head, sorted(blobs)) if blobs else set()
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return set()


def _occurrences(lines: list, block: list) -> int:
    n = len(block)
    return sum(1 for k in range(len(lines) - n + 1) if lines[k : k + n] == block)


def landable_under_hold(
    root: Path, run_id: str, own_plan: Optional[str], held: Mapping[str, str],
    split_only: frozenset = frozenset(),
) -> set:
    """The subset of `held` (`{path: halted holder run id}`, each path the landing run declares) this
    landing can still carry: the holder's recorded hunks are not in the file, or the run's own hunks
    split off as a settled blob. Any other path stays withheld, because its worktree bytes would carry
    the holder's hunks. A `split_only` path (a reviewer flagged its peer hunks out of the ask) is
    carried only through the split blob, and only when the split names an owner: an unrecorded peer hunk
    or an undeclared peer (`UNKNOWN_OWNER`) does not release it."""
    keep: set = set()
    with invariants_scope(root, run_id) as inv:
        for path, holder in held.items():
            if path not in split_only and not peer_hunks_present(root, holder, path):
                keep.add(path)
                continue
            settled: dict = {}
            found = unproduced_hunks(
                root, run_id, [path], own_plan=own_plan, advisories=[], settled=settled, invariants=inv,
            )
            entry = settled.get(path)
            if not found and entry is not None and entry["lines"] not in ("", UNATTRIBUTABLE_LINES):
                if path in split_only and entry["owner"] == UNKNOWN_OWNER:
                    continue
                keep.add(path)
    return keep


def peer_split(
    root: Path, run_id: str, paths: Sequence[str], *, own_plan: Optional[str] = None,
    untouched: Optional[list] = None, undetermined: Optional[list] = None, unattributable: Optional[dict] = None,
) -> tuple:
    """`(split, unsettled)` over `paths` the run declares. `split[path] = {"blob", "owner", "lines"}`: the sha
    of HEAD plus only the run's own hunks, for a path whose worktree bytes also carry hunks outside the run's
    `write_baseline` delta (a peer's), whatever the peer's liveness. `unsettled[path] = {"owner", "lines"}`:
    a path carrying a peer's hunks (or whose provenance is unreadable while a peer co-declares it) that cannot
    be split, naming the probable owner run. A path with no peer evidence appears in neither, nor does a
    declared path the run never rewrote (`untouched_declared`); a list passed as `untouched` receives those
    paths. A list passed as `undetermined` receives paths with unreadable ownership evidence.
    A dict passed as `unattributable` records unassigned spans on a split path or an unreadable
    provenance reason. Zero spawn; never raises."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release

    with invariants_scope(root, run_id), halted_hold_release.release_scope():  # one scope: the owner scan and the halted-holder scan share each run's records
        return _peer_split(Path(root), run_id, paths, own_plan, untouched, undetermined, unattributable)


def untouched_declared(root: Path, run_id: str, paths: Sequence[str]) -> list:
    """Sorted `paths` the run declares whose worktree bytes (checkin form) equal its `write_baseline`
    blob, differ from HEAD and match no kept blob of the run (a path at the manifest's `foreign_at_baseline` blob
    counts only when a kept blob matches): the run never rewrote them, so their in-tree bytes are what it declared
    and no peer is named for them. Zero spawn; never raises."""
    with invariants_scope(root, run_id):
        root = Path(root)
        return sorted({
            p for p in (str(raw or "").replace("\\", "/") for raw in paths)
            if p and _never_rewritten(root, run_id, p)
        })


def _never_rewritten(root: Path, run_id: str, path: str) -> bool:
    """See `untouched_declared`; False on any read failure (unknown is not untouched)."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import kept_work

        if not _declares(root, run_id, path):
            return False
        base = _inv(root, run_id).baseline()
        if base is None or base.get(path) is None:
            return False
        form = kept_work.checkin_form(root, path, (root / path).read_bytes())
        if form is None:
            return False
        sha = kept_work.blob_sha(form)
        head = head_blobs(root, [path]).get(path)
        if head is not None and head[1] == sha:
            return False
        obj = git_objects.read_object(resolve_git_common_dir(root), base[path])
        if obj is None or obj[0] != "blob":
            return False
        base_form = kept_work.checkin_form(root, path, obj[1])
        if base_form is None or kept_work.blob_sha(base_form) != sha:
            return False
        owned = any(
            kept_work.matches_committed(root, path, kept, sha) for kept in _inv(root, run_id).own_kept().get(path, ())
        )
        # invariant: bytes equal to the first-stage foreign dirt are the run's own only when an own kept blob matches
        # them (baseline snapshot); otherwise they are a peer's and fall to `_unproduced`, which splits them out.
        if _inv(root, run_id).foreign_at_baseline().get(path) == sha:
            return owned
        return not owned
    except Exception:  # noqa: BLE001
        return False


def _peer_split(
    root: Path, run_id: str, paths: Sequence[str], own_plan: Optional[str], untouched: Optional[list] = None,
    undetermined: Optional[list] = None, unattributable: Optional[dict] = None,
) -> tuple:
    split: dict = {}
    unsettled: dict = {}
    batch = sorted({p for p in (str(raw or "").replace("\\", "/") for raw in paths) if p})
    try:
        from coordinator_core.ops.dispatch_emit import landing_halted_view

        landing_halted_view.hint_index(root, batch)
    except Exception:  # noqa: BLE001 -- the hint only saves index walks
        pass
    token = _OWNER_BATCH.set({"paths": frozenset(batch), "holds": None, "halted": None})
    try:
        _peer_split_paths(root, run_id, paths, own_plan, untouched, split, unsettled, undetermined, unattributable)
    finally:
        _OWNER_BATCH.reset(token)
    return split, unsettled


def _peer_split_paths(
    root: Path, run_id: str, paths: Sequence[str], own_plan: Optional[str], untouched: Optional[list],
    split: dict, unsettled: dict, undetermined: Optional[list] = None, unattributable: Optional[dict] = None,
) -> None:
    for raw in paths:
        path = str(raw or "").replace("\\", "/")
        if not path:
            continue
        if _never_rewritten(root, run_id, path):
            if untouched is not None and path not in untouched:
                untouched.append(path)
            continue
        try:
            bad, own, head_bytes = _unproduced(root, run_id, path)
        except Exception as exc:  # noqa: BLE001 -- unreadable provenance names a peer only when one co-declares the path
            owner = _peer_owner(root, run_id, own_plan, path) or _parked_holder(root, run_id, own_plan, path)
            if owner is not None and not _may_name_owner(root, owner, path):
                owner = None
            if owner is not None and not _own_chain(root, run_id, owner):
                attributed = delta_attributed(root, owner, path)
                if attributed is not None:
                    split[path] = {"blob": attributed[0], "owner": owner, "lines": attributed[1]}
                else:
                    unsettled[path] = {"owner": owner, "lines": UNATTRIBUTABLE_LINES}
            elif owner is None and undetermined is not None and path not in undetermined and (
                not isinstance(exc, NoWriteBaseline) and _baseline_names(root, run_id, path)
                and not (_predecessor_measured(root, run_id, path) or _is_run_own_artifact(root, run_id, path))
            ):
                attributed = attribute_run_hunks(root, run_id, path)
                if attributed is None:
                    undetermined.append(path)
                elif attributed.get("refused"):
                    undetermined.append(path)
                    if unattributable is not None:
                        unattributable[path] = attributed["refused"]
                elif attributed["unattributable"]:
                    if _split_has_other_writer(root, run_id, path, own_plan, undetermined, unattributable):
                        lines = _recorded_peer_split(root, run_id, path, own_plan, split, unsettled)
                        if lines is None:
                            undetermined.append(path)
                        if unattributable is not None:
                            unattributable[path] = lines or attributed["unattributable"]
            continue
        if not bad:
            continue
        owner = _peer_owner(root, run_id, own_plan, path)
        if owner is not None and _own_chain(root, run_id, owner):
            continue
        if owner is None and _predecessor_measured(root, run_id, path):
            continue
        if owner is not None and _own_measured_past_finished(root, run_id, own_plan, path, owner):
            continue
        if owner is None:
            if not _split_has_other_writer(root, run_id, path, own_plan, undetermined, unattributable):
                continue
            lines = _recorded_peer_split(root, run_id, path, own_plan, split, unsettled)
            if lines is None and undetermined is not None:
                undetermined.append(path)
            elif lines is not None and unattributable is not None:
                unattributable[path] = lines
            continue
        blob = None
        if head_bytes is not None:
            try:
                blob = _settled_blob(root, path, head_bytes, own)
            except Exception:  # noqa: BLE001 -- an unsettleable path is named, not split
                blob = None
        try:
            lines = _line_spans(bad)
        except (ValueError, AttributeError):
            lines = bad
        if blob is not None:
            split[path] = {"blob": blob, "owner": owner, "lines": lines}
        else:
            unsettled[path] = {"owner": owner, "lines": lines}


def _split_has_other_writer(
    root: Path, run_id: str, path: str, own_plan: Optional[str],
    undetermined: Optional[list], unattributable: Optional[dict],
) -> bool:
    try:
        return _other_writer(root, run_id, path, own_plan)
    except Exception:  # noqa: BLE001 -- failed reads leave ownership undetermined
        if undetermined is not None and path not in undetermined:
            undetermined.append(path)
        if unattributable is not None:
            unattributable[path] = "unreadable"
        return False


def _other_writer(root: Path, run_id: str, path: str, own_plan: Optional[str] = None) -> bool:
    """True for recorded evidence of another writer; lookup errors propagate to the caller."""
    for holder in (_peer_owner, _parked_holder):
        owner = holder(root, run_id, own_plan, path)
        if owner is not None and owner != UNKNOWN_OWNER and not _own_chain(root, run_id, owner):
            return True
    if path in _inv(root, run_id).foreign_at_baseline():
        return True
    return any(path in journal or path in prints for journal, prints in _peer_records(root, run_id, own_plan))


def _peer_records(root: Path, run_id: str, own_plan: Optional[str]) -> Iterator[tuple[dict, dict]]:
    from coordinator_core.ops.dispatch_emit import sibling_claims

    batch = _OWNER_BATCH.get()
    if batch is not None and batch.get("unlanded") is not None:
        unlanded = batch["unlanded"]
    else:
        unlanded = list(sibling_claims._unlanded_run_ids(root, run_id, own_plan))
        if batch is not None:
            batch["unlanded"] = unlanded
    records = batch.setdefault("writer_records", {}) if batch is not None else {}
    for rid in unlanded:
        if rid not in records:
            if rid == run_id or _own_chain(root, run_id, rid):
                records[rid] = None
                continue
            records[rid] = _inv(root, run_id)._once(("writer_records", rid), lambda: _read_peer_records(root, rid))
        if records[rid] is not None:
            yield records[rid]


def _read_peer_records(root: Path, run_id: str) -> tuple[dict, dict]:
    from coordinator_core.ops.dispatch_emit import own_edit_journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(root, run_id)
    journal = own_edit_journal.entries(directory)
    prints = run_write_prints.read(root, run_id)
    for missing, record, empty_allowed in (
        (not journal, own_edit_journal.journal_path(directory), True),
        (prints is None, directory / run_write_prints.PRINTS_FILE, False),
    ):
        if not missing:
            continue
        try:
            size = record.stat().st_size
        except FileNotFoundError:
            continue
        if size or not empty_allowed:
            raise ValueError(f"unreadable provenance record: {record.name}")
    return journal, prints or {}


def _recorded_peer_split(
    root: Path, run_id: str, path: str, own_plan: Optional[str], split: dict, unsettled: dict,
) -> Optional[str]:
    """Record proven peer spans and split their blocks out when a blob can be assembled."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import kept_work, own_edit_journal

    try:
        common = resolve_git_common_dir(root)
        entry = head_blobs(root, [path]).get(path)
        head_bytes = git_objects.read_object(common, entry[1])[1] if entry else b""
        head = kept_work.checkin_form(root, path, head_bytes).splitlines(keepends=True)
        current = kept_work.checkin_form(root, path, (root / path).read_bytes()).splitlines(keepends=True)
        def blocks(image: bytes) -> set:
            lines = kept_work.checkin_form(root, path, image).splitlines(keepends=True)
            return {(i1, i2, tuple(lines[j1:j2])) for _, i1, i2, j1, j2 in _hunk_ops(head, lines)}

        foreign = _inv(root, run_id).foreign_at_baseline().get(path)
        peer = blocks(git_objects.read_object(common, foreign)[1]) if foreign else set()
        for journal, prints in _peer_records(root, run_id, own_plan):
            if path in journal:
                image, bad = own_edit_journal.replay_path(path, head_bytes if entry else None, journal[path], root=root)
                if bad or image is None:
                    return None
                peer.update(blocks(image))
            if prints.get(path):
                peer.update(blocks(git_objects.read_object(common, prints[path])[1]))
        own, excluded = [], []
        for _, i1, i2, j1, j2 in _hunk_ops(head, current):
            block = (i1, i2, tuple(current[j1:j2]))
            if block in peer:
                excluded.append(f"{j1 + 1},{max(1, j2 - j1)}")
                peer.remove(block)
            else:
                own.append((i1, i2, j1, j2))
        if excluded and not peer:
            lines = ", ".join(excluded)
            evidence = {"owner": UNKNOWN_OWNER, "lines": lines}
            try:
                blob = _settled_blob(root, path, head_bytes, own)
            except Exception:  # noqa: BLE001 -- proven spans survive an unsettleable split
                unsettled[path] = evidence
            else:
                split[path] = {**evidence, "blob": blob}
            return lines
    except Exception:  # noqa: BLE001 -- unreadable blocks leave ownership undetermined
        return None
    return None


def _baseline_names(root: Path, run_id: str, path: str) -> bool:
    """The run's write baseline records `path`, or cannot be read: either way provenance for it was owed."""
    try:
        base = _inv(root, run_id).baseline()
        return base is not None and path in base
    except Exception:  # noqa: BLE001
        return True


def parent_ask_ids(root: Path, run_id: str) -> list[str]:
    """The parent ask ids of `run_id`: its run record's `chain_parent` and its sizing's `em_analysis.ask_parent` parent
    id, in that order, deduplicated and `safe_id`-clean. The ask run a warp run was minted under records the run's own
    hunks, so the id is the run's own, never a peer's. `[]` when none or unreadable. Never raises."""
    found: list[str] = []
    try:
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import parse_ask_parent

        rec = rl.read_run(rl.run_dir(Path(root), run_id)) or {}
        found.append(rec.get(rl.CHAIN_PARENT_FIELD))
        sizing_rel = rec.get("sizing_rel")
        if isinstance(sizing_rel, str) and sizing_rel:
            import yaml

            doc = yaml.safe_load((Path(root) / sizing_rel).read_text(encoding="utf-8"))
            marker = parse_ask_parent((doc.get("em_analysis") or {}).get("ask_parent")) if isinstance(doc, dict) else None
            if marker is not None:
                found.append(marker[0])
        return list(dict.fromkeys(p for p in found if isinstance(p, str) and p and p != run_id and safe_id(p)))
    except Exception:  # noqa: BLE001 -- an unreadable record names no parent
        return [p for p in dict.fromkeys(found) if isinstance(p, str) and p and p != run_id]


def _own_chain(root: Path, run_id: str, owner: str) -> bool:
    """`owner` is `run_id`'s own chain (the ask run a warp run was chained from, or a resume ancestor):
    its hunks are this run's work, so splitting them out leaves a candidate missing half the change.
    Never raises; unreadable lineage is not kin."""
    try:
        from coordinator_core.ops.dispatch_emit.run_lineage import chain_kin

        return owner in parent_ask_ids(root, run_id) or owner in chain_kin(root, run_id, [owner])
    except Exception:  # noqa: BLE001
        return False


def _predecessor_measured(root: Path, run_id: str, path: str) -> bool:
    """A declared `path` a same-sizing predecessor measured as touched: with no live owner its hunks are
    this run's inherited work. False on any read failure."""
    try:
        return _declares(root, run_id, path) and path in _inv(root, run_id).predecessor_touched()
    except Exception:  # noqa: BLE001
        return False


def _own_measured_past_finished(root: Path, run_id: str, own_plan: Optional[str], path: str, owner: str) -> bool:
    """A declared `path` this run's own measurement covered whose only named owner is a finished run (not live,
    not a halted run still withholding the path): its hunks are the run's inherited work, not a live peer's.
    False on any read failure."""
    try:
        if not (_declares(root, run_id, path) and path in _inv(root, run_id).own_touched()):
            return False
        return _non_live(root, owner) and _halted_holder(root, run_id, own_plan, path) != owner
    except Exception:  # noqa: BLE001
        return False


def _peer_owner(root: Path, run_id: str, own_plan: Optional[str], path: str) -> Optional[str]:
    """First co-declaring peer run holding `path` against `run_id`, else the halted run withholding it, else None."""
    owners = _owners(root, run_id, path, own_plan)
    return owners[0] if owners else _halted_holder(root, run_id, own_plan, path) or _resumed_holder(root, run_id, path)


def _resumed_holder(root: Path, run_id: str, path: str) -> Optional[str]:
    """A peer re-armed after a halt and not landed whose declared writes name `path` and whose kept record
    still carries it, else None (never `run_id`'s chain kin; never raises)."""
    try:
        from coordinator_core.ops.dispatch_emit import (
            closure_recovery, co_tenant_kept, halted_hold_release, halted_holder_lookup, halted_run, live_run_writes,
        )
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        base = record_dir(root, "x").parent
        named = halted_holder_lookup.candidates(root, [path])
        if named is None:
            rids = [entry.name for entry in sorted(base.iterdir())] if base.is_dir() else []
        else:
            rids = [rid for rid in sorted(named) if (base / rid).is_dir()]
        for rid in rids:
            if rid == run_id or path not in co_tenant_kept.kept_paths(root, rid):
                continue
            marker = halted_run.read_strict(record_dir(root, rid))
            if not marker or marker.get("status") != halted_run.STATUS_RESUMED:
                continue
            manifest = json.loads((record_dir(root, rid) / "manifest.json").read_text(encoding="utf-8"))
            footprint = live_run_writes.manifest_footprint(manifest) if isinstance(manifest, dict) else None
            if footprint is None or path not in footprint or closure_recovery.run_landed_sha(root, rid) is not None:
                continue
            if not _own_chain(root, run_id, rid) and halted_hold_release.supersession_reason(root, rid) is None:
                return rid
        return None
    except Exception as exc:  # noqa: BLE001 -- an unreadable record names no holder
        print(f"[own-hunks] advisory: resumed-holder scan for {path} not read ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def _resumed_unlaunched(root: Path, owner: str) -> bool:
    """`owner`'s marker reads `resumed` but no live token backs it: the re-arm has not launched, so it writes nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    marker = halted_run.read_strict(record_dir(root, owner))
    return bool(marker) and marker.get("status") == halted_run.STATUS_RESUMED and not run_token.is_live(root, owner)


def _parked_holder(root: Path, run_id: str, own_plan: Optional[str], path: str) -> Optional[str]:
    """An unlanded, not-halted peer run (not `run_id`'s chain) whose kept blobs carry a hunk for `path` that
    sits in the worktree file, else None. Read-only; None when the scan cannot be read."""
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import sibling_claims

        batch = _OWNER_BATCH.get()
        if batch is not None and batch.get("unlanded") is not None:
            unlanded = batch["unlanded"]
        else:
            unlanded = list(sibling_claims._unlanded_run_ids(root, run_id, own_plan))
            if batch is not None:
                batch["unlanded"] = unlanded
        for rid in unlanded:
            if warp_run_deliverable._halted(root, rid) or _own_chain(root, run_id, rid):
                continue
            if (
                path in _inv(root, run_id).kept(rid) and _co_owner_live(root, rid, path)
                and peer_hunks_present(root, rid, path)
            ):
                return str(rid)
        return None
    except Exception:  # noqa: BLE001 -- an unreadable scan names no parked holder
        return None


def _owners(root: Path, run_id: str, path: str, own_plan: Optional[str]) -> list:
    """Every run co-declaring `path` that holds it against `run_id`, in hold order; [] when none or
    unreadable (owner naming is best effort)."""
    try:
        from coordinator_core.ops.dispatch_emit import peer_hunk_gate

        batch = _OWNER_BATCH.get()
        if batch is not None and path in batch["paths"]:
            if batch["holds"] is None:
                grouped: dict = {}
                everything = sorted(batch["paths"])
                batch["holds"] = grouped  # a failed scan stays answered: one failure, not one per path
                for held_path, holder in peer_hunk_gate.co_declared_peer_holds(
                    root, run_id, everything, everything, own_plan=own_plan,
                ):
                    grouped.setdefault(held_path, []).append(str(holder))
            return [h for h in batch["holds"].get(path, []) if _co_owner_live(root, h, path)]
        holds = peer_hunk_gate.co_declared_peer_holds(root, run_id, [path], [path], own_plan=own_plan)
        return [str(holder) for _p, holder in holds if _co_owner_live(root, str(holder), path)]
    except Exception:  # noqa: BLE001
        return []


def _non_live(root: Path, owner: str) -> bool:
    """The owner run is halted, or its emitting session is recorded and not live. An owner with no
    receipt is unknown, not dead; never raises (unknown is live)."""
    try:
        from coordinator_core.ops import warp_run_deliverable
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.session.liveness import session_live

        if warp_run_deliverable._halted(root, owner):
            return True
        if _resumed_unlaunched(root, owner):
            return True
        emitter = halted_run.recorded_emitter(root, owner)
        return emitter is not None and not session_live(emitter)
    except Exception:  # noqa: BLE001
        return False


def _settled_blob(root: Path, path: str, head_bytes: bytes, own: list) -> str:
    """Blob sha of HEAD with only the `own` opcodes `(i1, i2, j1, j2)` applied."""
    from coordinator_core.ops.dispatch_emit import co_declared_settle
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    hunks = [
        rhc.Hunk(
            path, i1 if i2 == i1 else i1 + 1, i2 - i1, j1 if j2 == j1 else j1 + 1, j2 - j1,
        )
        for i1, i2, j1, j2 in own
    ]
    return co_declared_settle.settled_blob(root, path, head_bytes, hunks)


def _is_run_own_artifact(root: Path, run_id: str, path: str) -> bool:
    """A stage, not a row, wrote the run's record dir, delivery note and sizings: no baseline exists
    for them and the run is their producer."""
    return _inv(root, run_id).own_artifacts().covers(path)


def _declares(root: Path, run_id: str, path: str) -> bool:
    """The run's manifest `rows[].writes` names `path`; a run with no baseline for it still owns
    the edits it declared. False on any read failure."""
    try:
        return path in _inv(root, run_id).declared()
    except Exception:  # noqa: BLE001 -- unknown is not declared
        return False


def _run_produced(root: Path, run_id: str, path: str) -> bool:
    """The run's own record produced `path`: its write_baseline names it, its manifest declares it,
    or it is a run-own artifact. False on any read failure (unknown is not attributable)."""
    try:
        base = _inv(root, run_id).baseline()
        if base is not None and path in base:
            return True
        return _declares(root, run_id, path) or _is_run_own_artifact(root, run_id, path)
    except Exception:  # noqa: BLE001 -- unknown stays a finding
        return False


def _wider_than_own_delta(root: Path, common: Path, run_id: str, path: str, committed_sha: str) -> bool:
    """`run_id` recorded an own delta for `path` and the committed bytes differ from it: a kept blob equal to the
    committed bytes is the whole staged image, peer hunks included, so it proves nothing. False when no delta
    is recorded or any read fails; never raises."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.ops.dispatch_emit import kept_work

        blob = recorded_own_delta(root, run_id).get(path)
        obj = git_objects.read_object(common, blob) if blob else None
        if obj is None or obj[0] != "blob":
            return False
        form = kept_work.checkin_form(root, path, obj[1])
        return form is not None and kept_work.blob_sha(form) != committed_sha
    except Exception:  # noqa: BLE001 -- unreadable evidence is none
        return False


def _unproduced(root: Path, run_id: str, path: str) -> tuple:
    """`(ranges, own, head_bytes)`: committed-side line ranges ("3-4, 9") of hunks no row produced
    ("" when all are produced); the produced hunks as `(i1, i2, j1, j2)` opcodes; the HEAD blob bytes
    (None when the path is absent from HEAD). A hunk outside the baseline-to-committed delta is produced
    only when a kept blob of `run_id` carries its exact block against HEAD, even when a peer's blob
    carries it too; any other hunk stays unattributed."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    common = resolve_git_common_dir(root)
    try:
        raw = (root / path).read_bytes()
    except FileNotFoundError:
        return "", [], None
    form = kept_work.checkin_form(root, path, raw)
    if form is None:
        raise ValueError("worktree bytes have no checkin form")
    committed = form.splitlines(keepends=True)

    entry = head_blobs(root, [path]).get(path)
    head: list = []
    head_bytes: Optional[bytes] = None
    if entry is not None:
        obj = git_objects.read_object(common, entry[1])
        if obj is None or obj[0] != "blob":
            raise ValueError(f"HEAD blob {entry[1]} unreadable")
        head_bytes = obj[1]
        head = head_bytes.splitlines(keepends=True)
    shared = _is_registry_surface(path)
    hunks = _hunk_ops(head, committed)
    if shared:
        hunks = _row_hunks(hunks)
    if not hunks:
        return "", [], head_bytes

    committed_sha = kept_work.blob_sha(form)
    inv = _inv(root, run_id)
    foreign_sha = inv.foreign_at_baseline().get(path)
    if not shared and foreign_sha is None and not _wider_than_own_delta(root, common, run_id, path, committed_sha):
        # a blob holding dirt that predates the run's first baseline proves nothing
        for kept in inv.own_kept().get(path, ()):
            if kept_work.matches_committed(root, path, kept, committed_sha):
                return "", [], head_bytes

    base = inv.baseline()
    if base is None or path not in base:
        if _is_run_own_artifact(root, run_id, path):
            return "", [], head_bytes
        if shared:
            return _registry_unbaselined(root, run_id, path, head, committed, hunks, head_bytes)
        raise NoWriteBaseline(entry[1] if entry is not None else None)
    old: list = []
    if base[path] is not None:
        obj = git_objects.read_object(common, base[path])
        if obj is None or obj[0] != "blob":
            raise ValueError(f"baseline blob {base[path]} unreadable")
        base_form = kept_work.checkin_form(root, path, obj[1])
        if base_form is None:
            raise ValueError("baseline bytes have no checkin form")
        old = base_form.splitlines(keepends=True)
    if rhc.exceeds_match_bound(old, committed):
        raise ValueError("baseline delta is too coarse to attribute")
    delta = rhc._delta_spans(old, committed)
    outside = [
        h for h in hunks
        if not any(a <= _span(h)[1] and _span(h)[0] <= b for a, b in delta)
    ]
    mine = _own_hunk_evidence(root, common, run_id, path, head) if outside else set()
    if mine and foreign_sha is not None:
        mine -= _kept_blocks(root, common, path, head, [foreign_sha])

    ranges: list = []
    own: list = []
    for hunk in hunks:
        _tag, i1, i2, j1, j2 = hunk
        block = (tuple(head[i1:i2]), tuple(committed[j1:j2]))
        if (hunk not in outside or block in mine) and not (
            shared and _names_absent_module(root, run_id, committed[j1:j2])
        ):
            own.append((i1, i2, j1, j2))
        else:
            ranges.append(f"{j1 + 1}-{j2}" if j2 > j1 + 1 else str(j1 + 1))
    return ", ".join(ranges), own, head_bytes


import re as _re

_MODULE_REF = _re.compile(r"coordinator_core(?:\.[A-Za-z_]\w*)+")


def _is_registry_surface(path: str) -> bool:
    """`path` is one of the registration surface files every run's rows share
    (`registration_quad_static.SURFACE_PATHS`). False when the set cannot be read."""
    try:
        from coordinator_core.authz.registration_quad_static import SURFACE_PATHS

        return path in SURFACE_PATHS
    except Exception:  # noqa: BLE001 -- an unreadable surface set marks nothing shared
        return False


def _row_hunks(hunks: list) -> list:
    """`hunks` with each pure insertion split into one hunk per inserted row, so adjacent rows of two
    runs are attributed apart."""
    out: list = []
    for tag, i1, i2, j1, j2 in hunks:
        if i1 == i2 and j2 - j1 > 1:
            out.extend((tag, i1, i2, j, j + 1) for j in range(j1, j2))
        else:
            out.append((tag, i1, i2, j1, j2))
    return out


def _module_refs(lines: Sequence[str]) -> list:
    """Dotted `coordinator_core...` names the `lines` mention, in order, deduped."""
    seen: dict = {}
    for line in lines:
        text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
        for name in _MODULE_REF.findall(text):
            seen.setdefault(name, None)
    return list(seen)


def _module_resolves(root: Path, name: str, owned: frozenset) -> bool:
    """`name` is a module file (or package) tracked at HEAD or a path the run owns. Never a shorter
    prefix: `coordinator_core` itself is always tracked."""
    from coordinator_core.git.git_state import head_blobs

    stem = name.replace(".", "/")
    candidates = [f"{stem}.py", f"{stem}/__init__.py"]
    if owned.intersection(candidates):
        return True
    return any(entry is not None for entry in head_blobs(root, candidates).values())


def _names_absent_module(root: Path, run_id: str, added: Sequence[str]) -> bool:
    """A registry hunk's added lines name a module neither tracked at HEAD nor declared, baselined or
    written by `run_id`: another run's row, whose module is not this landing's. False when nothing is
    named or the evidence is unreadable."""
    try:
        refs = _module_refs(added)
        if not refs:
            return False
        inv = _inv(root, run_id)
        owned = set(inv.declared()) | set(inv.baseline() or ()) | set(inv.own_touched())
        owned = frozenset(owned)
        return any(not _module_resolves(root, name, owned) for name in refs)
    except Exception:  # noqa: BLE001 -- unreadable evidence attributes nothing foreign
        return False


def _registry_unbaselined(
    root: Path, run_id: str, path: str, head: list, committed: list, hunks: list, head_bytes: Optional[bytes],
) -> tuple:
    """`_unproduced` for a registry surface path the run has no write_baseline blob for: a hunk is the
    run's only when it names a module the run declares or HEAD tracks; a hunk naming an absent module is
    foreign, and one naming no module cannot be attributed, so the whole path is held (`NoWriteBaseline`)."""
    ranges: list = []
    own: list = []
    for hunk in hunks:
        _tag, i1, i2, j1, j2 = hunk
        added = committed[j1:j2]
        if not _module_refs(added):
            raise NoWriteBaseline(_head_blob_sha(root, path))
        if _names_absent_module(root, run_id, added):
            ranges.append(f"{j1 + 1}-{j2}" if j2 > j1 + 1 else str(j1 + 1))
        else:
            own.append((i1, i2, j1, j2))
    return ", ".join(ranges), own, head_bytes


def _hunk_ops(head: list, committed: list) -> list:
    """Changed opcodes of `head` against `committed`; a middle past the match bound is split at patience
    anchors, so edits near both ends of a long file stay separate hunks, not one first-to-last span."""
    from coordinator_core.ops.dispatch_emit import own_hunk_stage

    return own_hunk_stage.hunk_ops(head, committed)


def attribute_run_hunks(root: Path, run_id: str, path: str) -> Optional[dict]:
    """`{"blob", "own", "unattributable"}` for `path`'s worktree hunks against HEAD: `blob` is the sha of HEAD
    plus only the hunks `run_id` wrote (a block in its replayed own-edits journal or in a write-print blob),
    `own` and `unattributable` are `start,count` line spans of the worktree hunks it did and did not write
    (empty when none). `{"refused": <text>}` alone when own-hunk staging refused the path (`OwnHunkRefused`), so the
    caller names the refusal as the path's reason. None when the worktree, HEAD or the run's records cannot be read.
    Zero spawn; never raises."""
    try:
        from coordinator_core.git import git_objects
        from coordinator_core.git.git_dir import resolve_git_common_dir
        from coordinator_core.git.git_state import head_blobs
        from coordinator_core.ops.dispatch_emit import kept_work, own_edit_journal, run_write_prints
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        root = Path(root)
        path = str(path or "").replace("\\", "/")
        if not path:
            return None
        common = resolve_git_common_dir(root)
        raw = (root / path).read_bytes()
        form = kept_work.checkin_form(root, path, raw)
        if form is None:
            return None
        entry = head_blobs(root, [path]).get(path)
        head_bytes = b""
        if entry is not None:
            obj = git_objects.read_object(common, entry[1])
            if obj is None or obj[0] != "blob":
                return None
            head_bytes = obj[1]
        head_form = kept_work.checkin_form(root, path, head_bytes)
        if head_form is None:
            return None
        head = head_form.splitlines(keepends=True)
        committed = form.splitlines(keepends=True)
        hunks = _hunk_ops(head, committed)

        rdir = record_dir(root, run_id)
        mine: set = set()
        journal = own_edit_journal.journal_path(rdir)
        if journal.exists():
            entries = own_edit_journal.entries(rdir)
            if not entries and journal.stat().st_size:
                return None
            if path in entries:
                image, _bad = own_edit_journal.replay_path(
                    path, head_bytes if entry is not None else None, entries[path], root=root,
                )
                replayed = kept_work.checkin_form(root, path, image) if image is not None else None
                if replayed is None:
                    return None
                kept = replayed.splitlines(keepends=True)
                for _tag, i1, i2, j1, j2 in _hunk_ops(head, kept):
                    mine.add((tuple(head[i1:i2]), tuple(kept[j1:j2])))
        printed = (run_write_prints.read(root, run_id) or {}).get(path)
        if printed:
            mine |= _kept_blocks(root, common, path, head, [printed])

        own: list = []
        own_ranges: list = []
        other_ranges: list = []
        for _tag, i1, i2, j1, j2 in hunks:
            span = f"{j1 + 1}-{j2}" if j2 > j1 + 1 else str(j1 + 1)
            if (tuple(head[i1:i2]), tuple(committed[j1:j2])) in mine:
                own.append((i1, i2, j1, j2))
                own_ranges.append(span)
            else:
                other_ranges.append(span)
        blob = _settled_blob(root, path, head_bytes, own)
        return {
            "blob": blob,
            "own": _line_spans(", ".join(own_ranges)),
            "unattributable": _line_spans(", ".join(other_ranges)),
        }
    except OwnHunkRefused as exc:
        return {"refused": str(exc)}
    except Exception:  # noqa: BLE001 -- unreadable evidence is None, never a verdict
        return None


def _line_spans(ranges: str) -> str:
    """`"235-240, 9"` (committed-side ranges) as comma-joined `start,count` spans: `"235,6, 9,1"`."""
    out = []
    for part in ranges.split(","):
        part = part.strip()
        if not part:
            continue
        first, _dash, last = part.partition("-")
        start = int(first)
        out.append(f"{start},{int(last) - start + 1 if last else 1}")
    return ", ".join(out)


def _span(hunk: tuple) -> tuple:
    """The doubled-index interval of a committed-side hunk, comparable with `rhc._delta_spans`."""
    _tag, _i1, _i2, j1, j2 = hunk
    return (2 * j1 + 1, 2 * j1 + 1) if j2 == j1 else (2 * (j1 + 1), 2 * j2)
