"""withheld-prints.json names the run's whole own-write set: withheld, kept.json and evicted.json paths,
on both the halt-commit and the land_run stamp paths; a path in none of them is never printed."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import halt_tree_evict, kept_work, land_run
from coordinator_core.ops.dispatch_emit.halted_record_ledger import _record_withheld_prints
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

REL = "state/warp/run-1"


def _seed(root):
    rec = root / REL
    (rec / halt_tree_evict.BLOBS_DIR).mkdir(parents=True)
    for name, data in (("w.py", b"w\n"), ("k.py", b"k\n"), ("e.py", b"head\n"), ("other.py", b"o\n")):
        (root / name).write_bytes(data)
    parked = b"evicted run bytes\n"
    (rec / halt_tree_evict.BLOBS_DIR / blob_sha(parked)).write_bytes(parked)
    (rec / halt_tree_evict.EVICTED_FILE).write_text(
        json.dumps({"e.py": {"blob": blob_sha(parked), "head": blob_sha(b"head\n")}}), encoding="utf-8"
    )
    kept_work.write(rec, {"c1": {"paths": {"k.py": blob_sha(b"k\n"), "gone.py": blob_sha(b"gone\n")}}}, None)
    return {"w.py": blob_sha(b"w\n"), "k.py": blob_sha(b"k\n"), "e.py": blob_sha(parked), "gone.py": blob_sha(b"gone\n")}


def _prints(root):
    return json.loads((root / REL / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))


def test_record_prints_withheld_kept_and_evicted_paths(tmp_path):
    want = _seed(tmp_path)
    paths: list = []

    _record_withheld_prints(tmp_path, REL, {"w.py": "run-dirt-uncommitted"}, paths)

    assert _prints(tmp_path) == want
    assert "other.py" not in _prints(tmp_path)
    assert paths == [f"{REL}/{WITHHELD_PRINTS_FILE}"]


def test_land_run_stamp_prints_the_whole_own_set(tmp_path):
    want = _seed(tmp_path)

    land_run._stamp_withheld_prints(
        tmp_path, {"committed": True, "withheld": {"w.py": "run-dirt-uncommitted"}, "record_dir": REL}
    )

    assert _prints(tmp_path) == want


def test_land_run_stamp_prints_kept_and_evicted_when_nothing_is_withheld(tmp_path):
    want = _seed(tmp_path)

    land_run._stamp_withheld_prints(tmp_path, {"committed": True, "record_dir": REL})

    assert _prints(tmp_path) == {p: f for p, f in want.items() if p != "w.py"}


def test_no_kept_or_evicted_record_prints_only_withheld(tmp_path):
    (tmp_path / REL).mkdir(parents=True)
    (tmp_path / "w.py").write_bytes(b"w\n")

    _record_withheld_prints(tmp_path, REL, {"w.py": "x"}, [])

    assert _prints(tmp_path) == {"w.py": blob_sha(b"w\n")}
