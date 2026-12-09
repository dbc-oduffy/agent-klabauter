"""The recorded test-leg verdict of a joint ``dispatch.land_run``: content key, record, in-flight marker and the
detached worker that runs the leg outside the warm op.

The record is ``joint-leg.json`` in the record dir of the sorted-first run id, written by temp file plus
``os.replace``. A record whose ``key`` differs from the landing's key is stale and reads as absent. One
``joint-leg-inflight`` marker per id set, whatever the key, keeps two joint legs from running at once.
Worker CLI: ``python <this file> --repo-root <root> --joint <id> <id> ...``; exit 0 green or pre_existing, 1 red,
2 anything else, an ``indeterminate`` verdict (a seed file absent from the tree) included.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.ops.dispatch_emit.landing_targeted_tests import ZERO_RUN_SELECTED_TEST_MISSING

RECORD_FILE = "joint-leg.json"
#: Verdict of a leg whose selected test file is absent from the tree it would run on: never green, never retried.
INDETERMINATE = "indeterminate"
INFLIGHT_FILE = "joint-leg-inflight"
_ABSENT = "-"


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def leg_key(head_sha: Optional[str], ids: Sequence[str], union: Sequence[str], composed: dict, root: Path, seeds: Sequence[str]) -> str:
    """sha256 over HEAD, the sorted ids and seeds, and per union path the git blob sha of its composed bytes, else
    of its worktree bytes (``-`` when the file is absent). In-process: no git spawn."""
    digest = hashlib.sha256()
    digest.update(f"head {head_sha or _ABSENT}\0".encode())
    for tag, items in (("ids", sorted(ids)), ("seeds", sorted(seeds))):
        digest.update(f"{tag} {json.dumps(items)}\0".encode())
    for path in sorted(union):
        if path in composed:
            blob = _blob_sha(composed[path])
        else:
            try:
                blob = _blob_sha((Path(root) / path).read_bytes())
            except OSError:
                blob = _ABSENT
        digest.update(f"{path}\0{blob}\0".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def missing_seeds(root: Path, seeds: Sequence[str], composed: dict) -> list:
    """The seed files (the path before ``::``; option-shaped seeds skipped) that are neither composed nor on disk under `root`."""
    gone = []
    for seed in seeds:
        path = str(seed).split("::", 1)[0].replace("\\", "/")
        if not path or path.startswith("-") or path in composed or (Path(root) / path).is_file():
            continue
        if path not in gone:
            gone.append(path)
    return gone


def _dir(root: Path, ids: Sequence[str]) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(Path(root), sorted(ids)[0])


def record_path(root: Path, ids: Sequence[str]) -> Path:
    """The id set's verdict record: ``joint-leg.json`` in the sorted-first run's record dir."""
    return _dir(root, ids) / RECORD_FILE


def _inflight_path(root: Path, ids: Sequence[str]) -> Path:
    return _dir(root, ids) / INFLIGHT_FILE


def read_fresh(root: Path, ids: Sequence[str], key: str) -> Optional[dict]:
    """The recorded verdict when its ``key`` equals `key`; None when absent, unreadable or keyed otherwise."""
    try:
        doc = json.loads(record_path(root, ids).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("key") == key and isinstance(doc.get("verdict"), str) else None


def clear(root: Path, ids: Sequence[str]) -> None:
    """Remove the id set's verdict record; absent is fine."""
    try:
        record_path(root, ids).unlink()
    except OSError:
        pass


def claim_inflight(root: Path, ids: Sequence[str], key: str = "") -> bool:
    """Create the id set's in-flight marker exclusively: False when a leg that is provably alive already holds it,
    whatever its key (`key` is accepted for the caller's symmetry and not used). A dead or never-started child's
    marker is replaced."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _inflight_held

    path = _inflight_path(root, ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return True
        except FileExistsError:
            try:
                if _inflight_held(path):
                    return False
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return False
        except OSError:
            return True
    return False


def release_inflight(root: Path, ids: Sequence[str]) -> None:
    """Remove the id set's in-flight marker; absent is fine."""
    try:
        _inflight_path(root, ids).unlink()
    except OSError:
        pass


def inflight_held(root: Path, ids: Sequence[str]) -> bool:
    """True when a live leg (or one inside its start grace) holds the id set's marker."""
    from coordinator_core.ops.dispatch_emit.clean_overlay_verify import _inflight_held

    try:
        return _inflight_held(_inflight_path(root, ids))
    except OSError:
        return False


def launch(root: Path, ids: Sequence[str], key: str, spawn=None) -> bool:
    """Claim the marker and start the worker detached; the caller never waits on it. True when a leg is running
    (started here, or already holding the marker, no second spawn); False, marker released, when the spawn failed."""
    if not claim_inflight(root, ids, key):
        return True
    if spawn is None:
        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached as spawn
    engine = Path(__file__).resolve().parents[3]
    if not spawn(str(engine), str(Path(__file__).resolve()), ["--repo-root", str(root), "--joint", *ids], low_priority=True):
        release_inflight(root, ids)
        return False
    return True


def _write_record(root: Path, ids: Sequence[str], doc: dict) -> None:
    path = record_path(root, ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".joint-leg-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(doc, fh, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _record_child_pid(root: Path, ids: Sequence[str]) -> None:
    path = _inflight_path(root, ids)
    try:
        if path.is_file():
            path.write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Worker entry: recompute the landing's union, seeds and key through ``land_run_joint.prepare``, run
    ``land_run_joint.run_leg`` and record the verdict under the key computed here."""
    from coordinator_core.ops.dispatch_emit import land_run_joint, test_leg_freshness

    parser = argparse.ArgumentParser(prog="joint_leg_verdict")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--joint", nargs="+", required=True)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    root = Path(args.repo_root).resolve()
    ids = sorted(dict.fromkeys(args.joint))
    _record_child_pid(root, ids)
    try:
        measured_at, head_sha = test_leg_freshness.started_stamp(root, None)
        ctx, refusal = land_run_joint.prepare(root, ids)
        if refusal is not None:
            print(f"joint leg not run: {refusal.get('error')}", file=sys.stderr)
            return 2
        key = leg_key(head_sha, ctx["ids"], ctx["union"], ctx["plan"]["composed"], root, ctx["seeds"])
        absent = missing_seeds(root, ctx["seeds"], ctx["plan"]["composed"])
        if absent:
            verdict = INDETERMINATE
            detail = "; ".join(f"{ZERO_RUN_SELECTED_TEST_MISSING}: {p}" for p in absent)
        elif ctx["seeds"]:
            verdict, detail = land_run_joint.run_leg(root, "+".join(ctx["ids"]), ctx["union"], ctx["seeds"])
        else:
            verdict, detail = "green", "no test seeds in the union"
        doc = test_leg_freshness.stamp(
            {"key": key, "verdict": verdict, "detail": detail, "seeds": list(ctx["seeds"]), "ids": ctx["ids"]},
            measured_at=measured_at, head_sha=head_sha,
        )
        _write_record(root, ids, doc)
        print(f"joint leg verdict: {verdict}")
        return {"green": 0, "pre_existing": 0, "red": 1}.get(verdict, 2)
    finally:
        release_inflight(root, ids)


if __name__ == "__main__":
    raise SystemExit(main())
