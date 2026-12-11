"""``plan_tree_eviction`` lands a run-owned path whose bytes equal the blob the run itself recorded, and parks the rest."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_check, halt_tree_evict, kept_work
from coordinator_core.ops.dispatch_emit.halted_record_eviction import (
    EVICTED_PARKED,
    landable_blobs,
    plan_tree_eviction,
    recorded_blobs,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REC = "state/warp/run-x"
GREEN = {"status": "pass", "status_after": "pass", "tests_run": 3, "failing": [], "over_budget": False}


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / REC).mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def _write(root: Path, rel: str, data: bytes) -> str:
    (root / rel).write_bytes(data)
    return kept_work.blob_sha(data)


def _record_evicted(root: Path, blobs: dict) -> None:
    index = {p: {"blob": sha, "head": sha} for p, sha in blobs.items()}
    (root / REC / halt_tree_evict.EVICTED_FILE).write_text(json.dumps(index), encoding="utf-8")


def _plan(root: Path, owned: list, withheld: dict | None = None):
    paths: list = []
    held = {} if withheld is None else withheld
    ev = plan_tree_eviction(root, REC, owned, set(owned), owned, held, paths)
    return ev, paths, held


def test_a_path_equal_to_its_evicted_blob_lands_and_is_not_parked(tmp_path):
    root = _root(tmp_path)
    sha = _write(root, "a.txt", b"one\n")
    _record_evicted(root, {"a.txt": sha})
    ev, paths, withheld = _plan(root, ["a.txt"], {"a.txt": "run-dirt-uncommitted"})
    assert ev is None and "a.txt" in paths and "a.txt" not in withheld


def test_a_path_equal_to_its_withheld_own_delta_blob_lands(tmp_path):
    root = _root(tmp_path)
    sha = _write(root, "a.txt", b"one\n")
    (root / REC / "withheld-own-delta.json").write_text(json.dumps({"paths": {"a.txt": {"blob": sha}}}), encoding="utf-8")
    ev, paths, _ = _plan(root, ["a.txt"])
    assert ev is None and paths == ["a.txt"]


def test_a_path_whose_bytes_differ_from_the_recorded_blob_is_still_parked(tmp_path):
    root = _root(tmp_path)
    _write(root, "a.txt", b"one\n")
    _record_evicted(root, {"a.txt": kept_work.blob_sha(b"older\n")})
    ev, paths, withheld = _plan(root, ["a.txt"])
    assert ev is not None and ev.evicted == ["a.txt"] and withheld["a.txt"] == EVICTED_PARKED
    assert "a.txt" not in paths


def test_a_path_with_no_recorded_blob_is_still_parked(tmp_path):
    root = _root(tmp_path)
    _write(root, "a.txt", b"one\n")
    ev, paths, withheld = _plan(root, ["a.txt"])
    assert ev is not None and withheld["a.txt"] == EVICTED_PARKED and "a.txt" not in paths


def test_a_peer_held_path_is_never_landed_though_its_bytes_match(tmp_path):
    root = _root(tmp_path)
    sha = _write(root, "a.txt", b"one\n")
    _record_evicted(root, {"a.txt": sha})
    ev, paths, withheld = _plan(root, ["a.txt"], {"a.txt": "peer-held"})
    assert ev is None and paths == [] and withheld == {"a.txt": "peer-held"}


def test_an_unimportable_py_equal_to_its_blob_is_still_parked(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sha = _write(root, "m.py", b"def broken(:\n")
    _record_evicted(root, {"m.py": sha})
    monkeypatch.setattr(halt_tree_check, "broken_paths", lambda r, own, ws: {p: "x" for p in own})
    ev, paths, withheld = _plan(root, ["m.py"])
    assert ev is not None and withheld["m.py"] == EVICTED_PARKED and "m.py" not in paths


def test_landable_set_is_the_tested_set_over_the_withheld_set():
    tested = {"a": "x", "b": "y", "c": "z"}
    assert landable_blobs(tested, {"a": "x", "b": "stale"}) == {"a": "x", "b": "y", "c": "z"}


def test_a_green_legs_tested_blobs_override_a_stale_withheld_blob(tmp_path):
    root = _root(tmp_path)
    a, b, c = (_write(root, f"{n}.txt", n.encode()) for n in "abc")
    _record_evicted(root, {"a.txt": a, "b.txt": kept_work.blob_sha(b"stale")})
    (root / REC / "test-leg.json").write_text(
        json.dumps({**GREEN, "tests_ran_at": "2026-12-11T00:00:00+00:00",
                    "tested_blobs": {"a.txt": a, "b.txt": b, "c.txt": c}}), encoding="utf-8")
    assert recorded_blobs(root, REC) == {"a.txt": a, "b.txt": b, "c.txt": c}
    ev, paths, withheld = _plan(root, ["a.txt", "b.txt", "c.txt"])
    assert ev is None and sorted(paths) == ["a.txt", "b.txt", "c.txt"] and withheld == {}


def test_a_red_legs_tested_blobs_vouch_for_nothing(tmp_path):
    root = _root(tmp_path)
    a = _write(root, "a.txt", b"a")
    (root / REC / "test-leg.json").write_text(
        json.dumps({**GREEN, "status_after": "fail", "tests_ran_at": "2026-12-11T00:00:00+00:00",
                    "tested_blobs": {"a.txt": a}}), encoding="utf-8")
    assert recorded_blobs(root, REC) == {}
    ev, paths, _ = _plan(root, ["a.txt"])
    assert ev is not None and paths != ["a.txt"]
