"""Live check: the commit step and review.prep yield only a run's own hunks from a shared file.

Builds scratch git repos under ``tempfile.mkdtemp`` holding a run record (manifest, stage-dirt snapshot whose pre-stage
blob carries another session's hunk, own-edit journal), then drives the installed ``commit_v2._rederive_unlandable``
(blob read back from the object store) and ``review_prep._own_hunk_views`` for the path, for a journal that replays on
HEAD and one whose old text only exists in the dirty tree. Prints ``OK commit-step own-only`` and
``OK review-prep own-only`` and exits 0 only when every case holds; a broken case prints a ``FAIL`` line.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(CHECKOUT))

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN = "ask-20261220T121459-aa11bb"
PATH = "pkg/shared.py"
FOREIGN = "FOREIGN-HUNK"
OWN = "OWN-HUNK"

NLINES = 300
FCTX = "FCTX-CONTEXT"
# (label, pre-stage edits, journal old, journal new, worktree edits, expected own-only edits)
CASES = (
    ("replaying", {NLINES: FOREIGN}, "line1\nline2", f"{OWN}\nline2", {1: OWN, NLINES: FOREIGN}, {1: OWN}),
    (
        "head-non-replaying", {2: FCTX, NLINES: FOREIGN}, f"{FCTX}\nline3", f"{FCTX}\n{OWN}",
        {2: FCTX, 3: OWN, NLINES: FOREIGN}, {3: OWN},
    ),
)


def _git(args: list, cwd: Path) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, creationflags=NO_WINDOW)
    if res.returncode != 0:
        raise RuntimeError(f"git {args!r} exited {res.returncode}: {res.stderr.decode('utf-8', 'replace')}")
    return res.stdout.decode("utf-8", "replace")


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, NLINES + 1)).encode("utf-8")


def _build(root: Path, pre_stage: dict, old: str, new: str, worktree: dict) -> None:
    """A repo at ``HEAD`` with an unedited ``PATH``; a recorded pre-stage blob, own journal edit and dirty worktree."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], root)
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        _git(["config", key, value], root)
    (root / ".git" / "info" / "exclude").write_text("state/warp/\n.coordinator-local/\n", encoding="utf-8")
    (root / PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / PATH).write_bytes(_text({}))
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "base"], root)
    base = _git(["rev-parse", "HEAD"], root).strip()
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"head_sha": base, "rows": [], "write_baseline": {}}), encoding="utf-8")
    (rdir / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": base}), encoding="utf-8")
    data = _text(pre_stage)
    sha = snap._blob_sha(data)
    (rdir / snap.PRE_STAGE_BLOB_DIR).mkdir(parents=True, exist_ok=True)
    (rdir / snap.PRE_STAGE_BLOB_DIR / sha).write_bytes(data)
    (rdir / snap.SNAPSHOT_FILE).write_text(json.dumps({"schema": snap._SCHEMA, "pre_stage": {PATH: sha}}), encoding="utf-8")
    own_edit_journal.append(rdir, PATH, "edit", old, new)
    (root / PATH).write_bytes(_text(worktree))


def _commit_step(root: Path) -> bytes:
    """The bytes ``commit_v2._rederive_unlandable`` stores for ``PATH``."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.ops.ceremony import commit_v2

    blobs, why = commit_v2._rederive_unlandable(root, RUN, [PATH], {}, [PATH])
    if PATH not in blobs:
        raise LookupError(f"file left out of the commit: {why.get(PATH)}")
    got = None
    for store in (resolve_git_common_dir(root), root):
        got = got or read_object(store, blobs[PATH])
    if got is None:
        raise LookupError("blob unreadable")
    return got[1]


def _review_prep(root: Path) -> bytes:
    """The view ``review_prep._own_hunk_views`` names for ``PATH``."""
    from unittest import mock

    from coordinator_core.ops import review_prep, warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import land_run

    # A halted peer holds the path, so the 300-line candidate is refused coarse and the journal image decides.
    with mock.patch.object(land_run, "foreign_halted_withheld", lambda r, rid, plan, paths: {PATH: "peer-run"}), \
            mock.patch.object(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {}):
        view = review_prep._own_hunk_views(root, RUN, [PATH]).get(PATH)
    if view is None or view.view is None:
        raise LookupError(f"no own view: {getattr(view, 'named', None)}")
    return view.view


def _verdict(label: str, got: bytes, own_only: dict) -> str:
    text = got.decode("utf-8", "replace")
    if FOREIGN in text or FCTX in text:
        return f"swept-foreign ({label})"
    if got != _text(own_only):
        return f"wrong-bytes ({label}): {text!r}"
    return ""


def main() -> int:
    from coordinator_core.git import call_io_scope  # noqa: F401  (engine importable)

    scratch = Path(tempfile.mkdtemp(prefix="own-delta-recorded-base-live-"))
    failures: list = []
    try:
        for stage, drive in (("commit-step", _commit_step), ("review-prep", _review_prep)):
            for label, pre, old, new, worktree, own_only in CASES:
                root = scratch / f"{stage}-{label}"
                _build(root, pre, old, new, worktree)
                try:
                    problem = _verdict(label, drive(root), own_only)
                except LookupError as exc:
                    problem = f"dropped ({label}): {exc}"
                if problem:
                    failures.append(f"FAIL {stage} {problem}")
            if not any(f.startswith(f"FAIL {stage} ") for f in failures):
                print(f"OK {stage} own-only")
        for line in failures:
            print(line)
        return 1 if failures else 0
    except Exception as exc:  # noqa: BLE001 -- a check that cannot run is a failure, not a pass
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
