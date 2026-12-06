"""The scope a refire inherits from the halted run it resumes.

``inherited_scope(root, resume)`` maps each path the predecessor withheld at its halt, each path its
reviewers applied a fix to, each path its ``kept.json`` and ``evicted.json`` hold, and each ``writes`` path of
its completed rows, to the origin that makes it the refire's own declared scope. Pure read: no git spawn.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ORIGIN_PREDECESSOR_WITHHELD = "predecessor-withheld"
ORIGIN_PREDECESSOR_KEPT = "predecessor-kept"
ORIGIN_PREDECESSOR_EVICTED = "predecessor-evicted"
ORIGIN_REVIEWER_APPLIED = "reviewer-applied"
ORIGIN_COMPLETED_ROW = "completed-row"

_RECORD_FILES = ("kept.json", "evicted.json")


def unparsable_records(home: Path) -> list:
    """Names of the ``kept.json`` / ``evicted.json`` files under ``home`` that exist but are not a JSON object."""
    bad = []
    for name in _RECORD_FILES:
        try:
            raw = (Path(home) / name).read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            bad.append(name)
            continue
        try:
            ok = isinstance(json.loads(raw.decode("utf-8")), dict)
        except ValueError:
            ok = False
        if not ok:
            bad.append(name)
    return bad


def advise_unparsable(home: Path) -> list:
    """Print one stderr advisory per unparsable record under ``home`` naming it; returns the names."""
    bad = unparsable_records(home)
    for name in bad:
        print(f"[refire] advisory: {Path(home) / name} is present but unreadable; it inherits no path", file=sys.stderr)
    return bad


def withheld_of(root: Path, resume: dict) -> dict:
    """``{path: reason}`` the predecessor withheld: the resume's own ``run_artifacts.withheld``, else
    the halt marker of ``resume["run_id"]``; ``{}`` when neither resolves."""
    arts = resume.get("run_artifacts")
    withheld = arts.get("withheld") if isinstance(arts, dict) else None
    if isinstance(withheld, dict):
        return withheld
    run_id = resume.get("run_id")
    from coordinator_core.ops._path_guard import safe_id

    if not (isinstance(run_id, str) and safe_id(run_id)):
        return {}
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_run import halted_withheld

    return halted_withheld(root / RECORD_DIR_ROOT / run_id)


def _reviewer_applied_of(root: Path, resume: dict) -> frozenset:
    """Paths the predecessor's reviewers fixed, from the ``inline_review`` its run record holds."""
    run_id = resume.get("run_id")
    from coordinator_core.ops._path_guard import safe_id

    if not (isinstance(run_id, str) and safe_id(run_id)):
        return frozenset()
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_outcome

    outcome = read_run_outcome(root, run_id)
    if outcome is None:
        return frozenset()
    _at, paths = land_run._fixes_integrated_at(root, outcome["inline_review"])
    return paths


def _completed_row_writes_of(root: Path, resume: dict) -> frozenset:
    """Every ``writes`` path of every row the predecessor's ``manifest.json`` staged, finished or not;
    empty when the run id is unsafe or the manifest is absent or malformed. A refire re-executes its
    own unfinished rows, so their writes are its scope as much as the completed rows' are."""
    run_id = resume.get("run_id")
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return frozenset()
    try:
        manifest = json.loads((record_dir(root, run_id) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    rows = manifest.get("rows") if isinstance(manifest, dict) else None
    if not isinstance(rows, list):
        return frozenset()
    out: set = set()
    for row in rows:
        writes = row.get("writes") if isinstance(row, dict) else None
        if isinstance(writes, list):
            out.update(w for w in writes if isinstance(w, str) and w)
    return frozenset(out)


def _predecessor_kept_and_evicted_of(root: Path, resume: dict) -> tuple:
    """``(kept paths, evicted paths)`` the predecessor's record holds, read from its ``kept.json`` and ``evicted.json``;
    an unparsable record yields no paths and an advisory naming it."""
    run_id = resume.get("run_id")
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return frozenset(), frozenset()
    from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work

    home = record_dir(root, run_id)
    advise_unparsable(home)
    return frozenset(kept_work.kept_fingerprints(home)), frozenset(halt_tree_evict._load(home))


def _adopted_of(root: Path, resume: dict, run_id: object) -> frozenset:
    """The adopted-draft paths recorded for the refire (``run_id``) or its predecessor; empty when none or unreadable."""
    from coordinator_core.ops.dispatch_emit.adopted_draft import adopted_paths

    out: set = set()
    for rid in (run_id, resume.get("run_id")):
        if isinstance(rid, str) and safe_id(rid):
            try:
                out |= adopted_paths(root, rid)
            except Exception:  # noqa: BLE001 -- an unreadable adoption record adopts nothing
                pass
    return frozenset(out)


def inherited_scope(root: Path, resume: object, run_id: object = None) -> dict:
    """``{path: origin}`` of the paths a refire of ``resume`` inherits as declared scope.

    Precedence on a shared path: ``predecessor-withheld``, ``predecessor-kept``, ``predecessor-evicted``,
    ``reviewer-applied``, ``completed-row``. ``{}`` when ``resume`` names no halted predecessor. A path the ask
    adopted as its own draft (``adopted_draft`` of ``run_id`` or of the predecessor) is run-owned, never inherited.
    """
    if not isinstance(resume, dict):
        return {}
    out: dict = {}
    for path in withheld_of(root, resume):
        if isinstance(path, str) and path:
            out[path] = ORIGIN_PREDECESSOR_WITHHELD
    kept, evicted = _predecessor_kept_and_evicted_of(root, resume)
    for path in sorted(kept):
        out.setdefault(path, ORIGIN_PREDECESSOR_KEPT)
    for path in sorted(evicted):
        out.setdefault(path, ORIGIN_PREDECESSOR_EVICTED)
    for path in _reviewer_applied_of(root, resume):
        out.setdefault(path, ORIGIN_REVIEWER_APPLIED)
    for path in _completed_row_writes_of(root, resume):
        out.setdefault(path, ORIGIN_COMPLETED_ROW)
    if out:
        for path in _adopted_of(root, resume, run_id):
            out.pop(path, None)
    return out
