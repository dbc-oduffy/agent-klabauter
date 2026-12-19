"""A run's touched file set comes from its own record (own-delta index) and the plan's declared writes: no listing of
the run records, no walk of the worktree; `touched.json` names exactly that set and a failed write never raises."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.ops.dispatch_emit import run_touched
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runC7Touched"
DECLARED = "t/a.py"
NEW = "t/new.py"
WRITTEN = "t/b.py"
PEER_DIRTY = "t/c.py"
SNAPSHOT_ONLY = "t/snap_only.py"


def _world(tmp_path):
    """HEAD holds the base; the run declares a.py and new.py (manifest), wrote b.py (index), and a peer left c.py dirty;
    50 foreign run dirs sit beside the run's own."""
    root, head = _repo(tmp_path)
    for rel in (DECLARED, NEW, WRITTEN, PEER_DIRTY, SNAPSHOT_ONLY):
        _write(root, rel, "X = 1\n")
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": [DECLARED, NEW]}), encoding="utf-8")
    for i in range(50):
        foreign = record_dir(root, f"foreign{i:02d}")
        foreign.mkdir(parents=True, exist_ok=True)
        (foreign / "manifest.json").write_text(json.dumps({"review_declared_paths": [f"t/foreign{i}.py"]}), encoding="utf-8")
    assert odi.append(record_dir(root, RUN), [odi.Entry(WRITTEN, "written", None, "test")])
    odi.append(record_dir(root, RUN), [odi.Entry(SNAPSHOT_ONLY, "snapshot", None, "test")])
    return root


class _Listings:
    """Counts directory listings and walks that name a path under `root`."""

    def __init__(self, monkeypatch, root: Path) -> None:
        self.root = os.path.normcase(os.fspath(root))
        self.calls: list = []
        real_scandir, real_listdir, real_walk = os.scandir, os.listdir, os.walk
        real_iterdir, real_glob, real_rglob = Path.iterdir, Path.glob, Path.rglob

        def note(kind: str, target) -> None:
            if not isinstance(target, (str, bytes, os.PathLike)):
                return
            text = os.fsdecode(target)
            if os.path.normcase(text).startswith(self.root):
                self.calls.append((kind, text))

        def scandir(path="."):
            note("scandir", path)
            return real_scandir(path)

        def listdir(path="."):
            note("listdir", path)
            return real_listdir(path)

        def walk(top, *a, **k):
            note("walk", top)
            return real_walk(top, *a, **k)

        def iterdir(self_):
            note("iterdir", self_)
            return real_iterdir(self_)

        def glob(self_, *a, **k):
            note("glob", self_)
            return real_glob(self_, *a, **k)

        def rglob(self_, *a, **k):
            note("rglob", self_)
            return real_rglob(self_, *a, **k)

        monkeypatch.setattr(os, "scandir", scandir)
        monkeypatch.setattr(os, "listdir", listdir)
        monkeypatch.setattr(os, "walk", walk)
        monkeypatch.setattr(Path, "iterdir", iterdir)
        monkeypatch.setattr(Path, "glob", glob)
        monkeypatch.setattr(Path, "rglob", rglob)


def test_the_set_is_declared_plus_written_never_a_peers_dirty_or_a_snapshot_only_path(tmp_path, monkeypatch):
    root = _world(tmp_path)

    got = cov.own_touched_paths(root, RUN)

    assert got == sorted([DECLARED, NEW, WRITTEN])
    assert PEER_DIRTY not in got and SNAPSHOT_ONLY not in got


def test_reading_the_set_lists_no_run_records_and_walks_no_worktree(tmp_path, monkeypatch):
    root = _world(tmp_path)
    cov.own_touched_paths(root, RUN)  # seed once: the seed fold is the one-time cost, not the per-commit read
    listings = _Listings(monkeypatch, root)

    got = cov.own_touched_paths(root, RUN)

    assert got == sorted([DECLARED, NEW, WRITTEN])
    warp = [c for c in listings.calls if "state" + os.sep + "warp" in c[1] or "scratch" + os.sep + "warp" in c[1]]
    assert warp == [], warp
    assert listings.calls == [], listings.calls


def test_the_first_read_that_seeds_the_index_lists_no_run_records_either(tmp_path, monkeypatch):
    root = _world(tmp_path)
    listings = _Listings(monkeypatch, root)

    assert cov.own_touched_paths(root, RUN) == sorted([DECLARED, NEW, WRITTEN])

    own = os.fspath(record_dir(root, RUN))
    records = [
        c for c in listings.calls
        if c[1] != own and ("state" + os.sep + "warp" in c[1] or "scratch" + os.sep + "warp" in c[1])
    ]
    assert records == [], records
    assert not [c for c in listings.calls if c[0] == "walk"], listings.calls


def test_write_touched_json_names_exactly_the_set_sorted_in_the_run_record_dir(tmp_path):
    root = _world(tmp_path)

    written = run_touched.write_touched_json(root, RUN)

    target = record_dir(root, RUN) / "touched.json"
    assert written == str(target)
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc == {"run_id": RUN, "paths": sorted([DECLARED, NEW, WRITTEN])}
    assert not list(target.parent.glob("touched.json.*")), "atomic replace leaves no temp file"


def test_a_failed_write_is_logged_and_never_raises(tmp_path, monkeypatch, capsys):
    root = _world(tmp_path)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(cov, "own_touched_paths", boom)

    assert run_touched.write_touched_json(root, RUN) is None
    assert "touched.json not written" in capsys.readouterr().err
    assert not (record_dir(root, RUN) / "touched.json").exists()


@pytest.mark.parametrize("bad", [None, "", 7])
def test_a_missing_run_id_writes_nothing(tmp_path, bad):
    assert run_touched.write_touched_json(tmp_path, bad) is None


def test_the_terminal_commit_writes_the_pointer_before_the_worktree_snapshot():
    src = (Path(run_touched.__file__).with_name("terminal_commit.py")).read_text(encoding="utf-8")

    write_at = src.index("_run_touched.write_touched_json(")
    snapshot_at = src.index("snapshot = _worktree_snapshot(")

    assert write_at < snapshot_at
