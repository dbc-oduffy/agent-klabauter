"""land_run_halt._land commits no path the repo's ignore rules match, and names each in ignored_excluded."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    _git,
    _record,
    _write,
    repo,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

OWN = "pkg/own.py"
RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"


@pytest.fixture
def halted_py(repo, monkeypatch):
    _write(repo, OWN, "V = 0\n")
    _git(repo, "add", "pkg")
    _git(repo, "commit", "-q", "-m", "seed pkg")
    head_blob = _git(repo, "rev-parse", f"HEAD:{OWN}").strip()
    _write(repo, OWN, "V = 1\nNEW = 2\n")
    _record(repo)
    _write(repo, f"{RUN_DIR}/manifest.json", json.dumps({"rows": [], "doc_writes": [], "write_baseline": {OWN: head_blob}}))
    _write(repo, f"{RUN_DIR}/measured-rev.json", json.dumps({"paths": [OWN], "removed": []}))
    monkeypatch.setattr(halted_record_commit, "_run_written", lambda *_a, **_k: [])
    return repo


def _committed(root, out) -> set:
    return set(_git(root, "show", "--name-only", "--format=", out["sha"]).split())


def _ignore_evicted(root) -> None:
    info = root / ".git" / "info"
    info.mkdir(exist_ok=True)
    with (info / "exclude").open("a", encoding="utf-8") as fh:
        fh.write(f"\n{RUN_DIR}/evicted.json\n{RUN_DIR}/withheld-blobs/\n")


def test_an_eviction_lands_no_ignored_path_and_names_each(halted_py):
    _ignore_evicted(halted_py)

    out = _call(halted_py, LEDGER, **PASSING)

    assert out["evicted"] == [OWN], out
    assert out["committed"] is True, out
    landed = _committed(halted_py, out)
    assert not {p for p in landed if p.endswith("evicted.json") or "/withheld-blobs/" in p}, landed
    excluded = set(out["ignored_excluded"])
    assert f"{RUN_DIR}/evicted.json" in excluded
    assert any((halted_py / RUN_DIR / "withheld-blobs").iterdir()), "the evicted bytes were not kept on disk"
    assert excluded.isdisjoint(landed)
    assert f"{RUN_DIR}/halted.json" in landed


def test_an_unignored_eviction_still_lands_its_record(halted_py):
    info = halted_py / ".git" / "info" / "exclude"
    if info.exists():
        info.write_text("", encoding="utf-8")
    _write(halted_py, ".gitignore", "")

    out = _call(halted_py, LEDGER, **PASSING)

    assert out["committed"] is True, out
    assert f"{RUN_DIR}/evicted.json" in _committed(halted_py, out)
    assert f"{RUN_DIR}/evicted.json" not in out.get("ignored_excluded", [])
