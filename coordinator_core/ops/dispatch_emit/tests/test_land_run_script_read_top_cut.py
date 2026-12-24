"""land_run.script_read residue: the per-path and per-record-dir reads keep their answers."""
from __future__ import annotations

import hashlib

from coordinator_core.ops.dispatch_emit import land_run
from pathlib import Path


def _sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def test_worktree_blob_hashes_a_file_and_reads_absent_and_dir_as_none(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"hello\n")
    (tmp_path / "d").mkdir()
    assert land_run._worktree_blob(tmp_path, "a.txt") == _sha(b"hello\n")
    assert land_run._worktree_blob(tmp_path, "missing.txt") is None
    assert land_run._worktree_blob(tmp_path, "d") is None


def test_worktree_blob_does_not_stat_before_the_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.txt").write_bytes(b"x\n")
    calls = []
    real = type(tmp_path).is_file

    def spy(self) -> bool:
        calls.append(str(self))
        return real(self)

    monkeypatch.setattr(type(tmp_path), "is_file", spy)
    land_run._worktree_blob(tmp_path, "a.txt")
    assert [c for c in calls if c.endswith("a.txt")] == []


def test_superseded_finds_an_earlier_same_sizing_dir_and_skips_a_malformed_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = tmp_path / land_run.RECORD_DIR_ROOT
    earlier = "ask-20261030T100000-aaaaaa"
    other = "ask-20261030T110000-bbbbbb"
    for name, sizing in ((earlier, "state/sizings/2026-10-30-x-111111.yaml"), (other, "state/sizings/2026-10-30-y.yaml")):
        (rec / name).mkdir(parents=True)
        (rec / name / "run.json").write_text('{"sizing_rel": "%s"}' % sizing, encoding="utf-8")
    (rec / "ask-20261030T120000-cccccc").mkdir()  # no run.json: unreadable, skipped

    seen = {}

    def fake_superseded_runs(root, run_id, sizing_rel, candidates, live_run_ids=()):
        seen.setdefault("candidates", list(candidates))
        return ()

    from coordinator_core.ops.dispatch_emit import run_artifacts, run_token

    monkeypatch.setattr(run_artifacts, "superseded_runs", fake_superseded_runs)
    monkeypatch.setattr(run_token, "held_records", lambda root: [])
    out = land_run._superseded(
        tmp_path, "ask-20261030T200000-dddddd", "state/sizings/2026-10-30-x-111111.yaml", object(), run_token,
    )
    assert out == ((), set())
    assert seen["candidates"] == [f"{land_run.RECORD_DIR_ROOT}/{earlier}/run.json"]


# ---- the halted scan answers from the withheld index -------------------------------------------

import json
import time

import pytest

from coordinator_core.ops.dispatch_emit import (
    halted_hold_release, halted_holder_lookup, halted_run, halted_withheld_index, sibling_claims,
)
from coordinator_core.session import core as session_core

WANTED = "src/landing.py"
SESSION = "5e1f0000-0000-4000-8000-0000000000c2"


def _run_id(n: int) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{n:06x}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    # The cold lookup build reads old records in its own thread; these tests count the caller's reads.
    monkeypatch.setattr(halted_holder_lookup, "_start_rebuild", lambda root: None)
    session_core.init(SESSION, cwd=str(root))
    return root


def _halted(root, n: int, withheld: str) -> str:
    run_id = _run_id(n)
    rdir = root / land_run.RECORD_DIR_ROOT / run_id
    rdir.mkdir(parents=True)
    (root / withheld).parent.mkdir(parents=True, exist_ok=True)
    (root / withheld).write_text("dirty\n", encoding="utf-8")
    marker = {"status": "halted", "run_artifacts": {"withheld": {withheld: "left in tree"}}}
    (rdir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    return run_id


@pytest.fixture
def marker_reads(monkeypatch: pytest.MonkeyPatch):
    seen: list = []
    real = halted_run._marker_text

    def spy(record_dir) -> str:
        seen.append(record_dir.name)
        return real(record_dir)

    monkeypatch.setattr(halted_run, "_marker_text", spy)
    return seen


def _scan_reads(root, seen: list) -> int:
    halted_withheld_index.rebuild(root)  # the index is built once, as it is on a live box
    seen.clear()
    land_run.foreign_halted_withheld(root, "ask-own", None, [WANTED])
    sibling_claims.halted_records(root, "ask-own", [WANTED])
    return len(seen)


def test_marker_reads_do_not_grow_with_halted_runs_that_withhold_nothing_of_the_landing(
    tmp_path: Path, repo, marker_reads
) -> None:
    for n in range(1, 7):
        _halted(repo, n, f"elsewhere/{n}.py")
    few = _scan_reads(repo, marker_reads)
    for n in range(7, 13):
        _halted(repo, n, f"elsewhere/{n}.py")
    many = _scan_reads(repo, marker_reads)
    assert few == many == 0


def test_a_run_withholding_a_landing_path_still_holds_it_and_is_the_only_marker_read(repo, marker_reads) -> None:
    for n in range(1, 6):
        _halted(repo, n, f"elsewhere/{n}.py")
    holder = _halted(repo, 9, WANTED)
    halted_withheld_index.rebuild(repo)
    marker_reads.clear()
    assert land_run.foreign_halted_withheld(repo, "ask-own", None, [WANTED]) == {WANTED: holder}
    assert {name for name in marker_reads} == {holder}


def test_a_directory_withhold_over_a_landing_path_is_not_cleared(repo) -> None:
    holder = _halted(repo, 1, "src")
    halted_withheld_index.rebuild(repo)
    assert holder not in sibling_claims.index_clear_runs(repo, [WANTED])


def test_a_run_without_an_index_entry_has_its_marker_read(repo, marker_reads) -> None:
    holder = _halted(repo, 1, WANTED)
    halted_withheld_index.rebuild(repo)
    halted_withheld_index.remove_run(repo, holder)
    marker_reads.clear()
    assert sibling_claims.index_clear_runs(repo, [WANTED]) == frozenset()
    with halted_hold_release.release_scope():
        halted_hold_release.record_stamps(repo)  # the landing's own pass holds this view
        assert [r.name for r, _ in sibling_claims.halted_records(repo, "ask-own", [WANTED])] == [holder]
    assert holder in marker_reads


def test_an_unreadable_index_entry_falls_back_to_the_marker(repo) -> None:
    holder = _halted(repo, 1, WANTED)
    halted_withheld_index.rebuild(repo)
    (repo / halted_withheld_index.INDEX_DIR / f"{holder}.json").write_text("{not json", encoding="utf-8")
    assert sibling_claims.index_clear_runs(repo, [WANTED]) == frozenset()
    assert [r.name for r, _ in sibling_claims.halted_records(repo, "ask-own", [WANTED])] == [holder]


def test_a_declared_only_entry_is_not_cleared(repo) -> None:
    run_id = _run_id(1)
    (repo / land_run.RECORD_DIR_ROOT / run_id).mkdir(parents=True)
    halted_withheld_index.rebuild(repo)
    halted_withheld_index.record_declared(repo, run_id, ["other/x.py"])
    assert sibling_claims.index_clear_runs(repo, [WANTED]) == frozenset()


def test_a_corrupt_marker_of_an_unindexed_run_still_holds_every_landing_path(repo) -> None:
    bad = repo / land_run.RECORD_DIR_ROOT / _run_id(1)
    bad.mkdir(parents=True)
    (bad / "halted.json").write_text("{corrupt", encoding="utf-8")
    halted_withheld_index.rebuild(repo)
    assert land_run.foreign_halted_withheld(repo, "ask-own", None, [WANTED]) == {
        WANTED: land_run.UNREADABLE_HALT_RECORD
    }


_SPAN_MODULES = (
    "coordinator_core.ops.dispatch_emit.credit_gate",
    "coordinator_core.ops.dispatch_emit.requirements_ledger",
    "coordinator_core.ops.dispatch_emit.terminal_commit_ledger",
    "coordinator_core.ops.dispatch_emit.upstream_behind",
    "coordinator_core.ops.dispatch_emit.run_artifacts",
    "coordinator_core.ops.dispatch_emit.edit_guarded",
    "coordinator_core.ops.dispatch_emit.agent_route",
    "coordinator_core.ops.review_mint.wave_bookkeeping",
    "coordinator_core.ops.workflow_fire.finalizer",
    "coordinator_core.ops.ceremony",
)


@pytest.mark.spawns_process
def test_engine_load_of_land_run_pays_the_modules_the_script_read_span_reaches() -> None:
    import subprocess
    import sys

    code = (
        "import sys, coordinator_core.ops.dispatch_emit.land_run;"
        f"print([m for m in {list(_SPAN_MODULES)!r} if m not in sys.modules])"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout.strip() == "[]", proc.stderr[-400:] or proc.stdout


def test_the_span_body_holds_no_function_local_import_of_its_hoisted_modules() -> None:
    import inspect

    src = inspect.getsource(land_run._land_inner)
    start = src.index('land_deadline.check("land_run.script_read")')
    end = src.index('land_deadline.mark("land_run.dirty_scan")')
    span = src[start:end]
    for name in ("credit_gate", "requirements_ledger", "upstream_behind", "wave_bookkeeping", "run_artifacts", "run_token", "MARKER_PREFIX"):
        assert not any(ln.lstrip().startswith("from ") and name in ln for ln in span.splitlines()), name


@pytest.mark.parametrize("plan_path", [None, "", "docs/plans/2026-12/p-1.md", "docs\\plans\\p-2.md"])
def test_emit_sidecar_dir_matches_emits_own_derivation(plan_path) -> None:
    from coordinator_core.ops.dispatch_emit import emit

    assert land_run._emit_sidecar_dir(plan_path, "C1") == emit._sidecar_dir_memo(
        emit._SIDECAR_WORKFLOW, emit._sidecar_run_key(plan_path), "C1"
    )


@pytest.mark.spawns_process
def test_artifact_delivery_validation_does_not_import_emit() -> None:
    import subprocess
    import sys

    code = (
        "import sys, coordinator_core.ops.dispatch_emit.land_run as lr;"
        "d = lr._emit_sidecar_dir('docs/plans/p.md', 'C1');"
        "print(d.endswith('/emit/p/C1/'), 'coordinator_core.ops.dispatch_emit.emit' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout.strip().splitlines()[-1] == "True False", proc.stderr[-400:] or proc.stdout
