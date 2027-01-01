"""hunk_provenance and halted_run_write_claims ask only the runs the kept lookup names, and answer as the full walk."""

from __future__ import annotations

import calendar
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_holder_lookup as lookup
from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run, halted_withheld_index
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

PATH = "pkg/held.py"
ASKER = "warp-x-20260101T000000-0a0a0a"


@pytest.fixture(autouse=True)
def _no_background_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "_start_rebuild", lambda root: None)


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q")
    (root / PATH).write_text("base = 1\n", encoding="utf-8")
    _git(root, "add", "--", PATH)
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (root / PATH).write_text("base = 2\n", encoding="utf-8")
    return root


def _name(n: int) -> str:
    return f"warp-x-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{n:06x}"


def _run(root: Path, n: int, path: str = PATH, status: str = "halted", keep: bool = False) -> str:
    run_id = _name(n)
    home = root / "state" / "warp" / run_id
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(json.dumps({"rows": [{"writes": [path]}]}), encoding="utf-8")
    if keep:
        (home / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {path: "0" * 40}}}}), encoding="utf-8")
    halted_run._write(home, {"status": status, "run_artifacts": {"withheld": {path: "left in tree"}}})
    return run_id


def _spine_run(root: Path, n: int, plan_rows: str, *, plan_named: bool = True) -> str:
    """A halted run that declares no writes: its sizing names a plan whose spine holds `plan_rows`."""
    run_id = _name(n)
    home = root / "state" / "warp" / run_id
    home.mkdir(parents=True)
    sizing = root / "state" / "sizings" / f"{run_id}.yaml"
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text(f"plan: docs/{run_id}.md\n" if plan_named else "status: open\n", encoding="utf-8")
    _plan(root, run_id, plan_rows)
    (home / "run.json").write_text(json.dumps({"sizing_rel": f"state/sizings/{run_id}.yaml"}), encoding="utf-8")
    halted_run._write(home, {"status": "halted"})
    return run_id


def _plan(root: Path, run_id: str, rows: str) -> None:
    plan = root / "docs" / f"{run_id}.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}\n```\n", encoding="utf-8")


def _age(root: Path) -> None:
    """Set record dirs, sizings and plans back past the 2 s rule, so their stamps are stored as synced."""
    past = time.time() - 60
    for base in (root / "state" / "warp", root / "state" / "sizings", root / "docs"):
        for each in base.rglob("*") if base.is_dir() else ():
            os.utime(each, (past, past))


def _build(root: Path) -> None:
    halted_withheld_index.rebuild(root)
    _age(root)
    lookup.rebuild(root)


def _opened(monkeypatch: pytest.MonkeyPatch) -> set:
    opened: set = set()
    real = halted_run._marker_text
    monkeypatch.setattr(halted_run, "_marker_text", lambda rdir: opened.add(Path(rdir).name) or real(rdir))
    return opened


def _claims(root: Path) -> dict:
    return wrd.halted_run_write_claims(root, [PATH], exclude_run=None)


@pytest.mark.parametrize("spine_only", [False, True])
def test_run_reads_are_equal_at_50_and_500_halted_runs(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, spine_only: bool,
) -> None:
    counts = {}
    for others in (50, 500):
        root = tmp_path_factory.mktemp(f"r{others}") / "repo"
        (root / "pkg").mkdir(parents=True)
        _git(root, "init", "-q")
        (root / PATH).write_text("dirty\n", encoding="utf-8")
        holder = _run(root, 1, status="resumed", keep=True)
        for n in range(others):
            if spine_only:
                _spine_run(root, 100 + n, f"- id: C1\n  writes: [other_{n}.py]")
            else:
                _run(root, 100 + n, f"other_{n}.py", status="resumed" if n % 2 else "halted", keep=True)
        _build(root)
        with monkeypatch.context() as patch:
            opened = _opened(patch)
            _claims(root)
            assert hp._resumed_holder(root, ASKER, PATH) == holder
        counts[others] = len(opened)
    assert counts[50] == counts[500]


def test_resumed_holder_is_named_as_by_the_full_walk_also_beside_a_corrupt_marker(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder = _run(repo, 2, status="resumed", keep=True)
    corrupt = _name(1)
    (repo / "state" / "warp" / corrupt).mkdir()
    (repo / "state" / "warp" / corrupt / "halted.json").write_text("{not json", encoding="utf-8")
    _build(repo)
    assert corrupt in lookup.candidates(repo, [PATH])
    assert hp._resumed_holder(repo, ASKER, PATH) == holder
    monkeypatch.setattr(lookup, "candidates", lambda *a, **k: None)
    assert hp._resumed_holder(repo, ASKER, PATH) == holder


@pytest.mark.parametrize("status", ["superseded", "landed", "closed", "retracted"])
def test_terminal_runs_are_never_named(repo: Path, status: str) -> None:
    _run(repo, 1, status=status, keep=True)
    _build(repo)
    assert hp._resumed_holder(repo, ASKER, PATH) is None
    assert _claims(repo) == {}


def test_a_resumed_run_of_a_superseded_sizing_is_not_a_resumed_holder(repo: Path) -> None:
    run_id = _run(repo, 1, status="resumed", keep=True)
    home = repo / "state" / "warp" / run_id
    sizing = repo / "state" / "sizings" / "s.yaml"
    sizing.parent.mkdir(parents=True)
    sizing.write_text("status: superseded\n", encoding="utf-8")
    (home / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    _build(repo)
    assert hp._resumed_holder(repo, ASKER, PATH) is None


def test_resumed_run_without_a_manifest_ends_the_scan_with_no_holder(repo: Path) -> None:
    run_id = _run(repo, 1, status="resumed", keep=True)
    (repo / "state" / "warp" / run_id / "manifest.json").unlink()
    _run(repo, 2, status="resumed", keep=True)
    _build(repo)
    assert hp._resumed_holder(repo, ASKER, PATH) is None


def test_write_claims_are_the_same_with_and_without_the_lookup(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    halted = _run(repo, 1)
    _run(repo, 2, status="superseded")
    _run(repo, 3, "pkg")
    _run(repo, 4, "elsewhere.py")
    corrupt = _name(5)
    (repo / "state" / "warp" / corrupt).mkdir()
    (repo / "state" / "warp" / corrupt / "halted.json").write_text("{not json", encoding="utf-8")
    scratch = repo / "scratch" / "warp" / _name(6)
    scratch.mkdir(parents=True)
    halted_run._write(scratch, {"status": "halted", "run_artifacts": {"withheld": {PATH: "left"}}})
    _build(repo)

    narrowed = _claims(repo)
    monkeypatch.setattr(lookup, "candidates", lambda *a, **k: None)
    assert narrowed == _claims(repo)
    assert halted in narrowed[PATH]


def test_an_empty_plan_spine_is_found_once_it_names_the_path(repo: Path) -> None:
    run_id = _spine_run(repo, 1, "[]")
    _build(repo)
    assert run_id not in lookup.candidates(repo, [PATH])
    _plan(repo, run_id, f"- id: C1\n  writes: [{PATH}]")
    assert run_id in lookup.candidates(repo, [PATH])


def test_a_sizing_that_gains_its_plan_later_is_followed(repo: Path) -> None:
    run_id = _spine_run(repo, 1, f"- id: C1\n  writes: [{PATH}]", plan_named=False)
    _build(repo)
    assert run_id not in lookup.candidates(repo, [PATH])
    (repo / "state" / "sizings" / f"{run_id}.yaml").write_text(f"plan: docs/{run_id}.md\n", encoding="utf-8")
    assert run_id in lookup.candidates(repo, [PATH])


def test_a_spine_run_first_synced_under_another_landing_is_found_for_its_own_path(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_hold_release, peer_hunk_gate

    lookup.rebuild(repo)
    run_id = _spine_run(repo, 1, f"- id: C1\n  writes: [{PATH}]\n- id: C2\n  writes: [other.py]")
    with halted_hold_release.release_scope(), peer_hunk_gate._spine_wanted({"other.py"}):
        lookup.candidates(repo, ["other.py"])
    assert run_id in lookup.candidates(repo, [PATH])


def test_a_commit_request_written_after_the_post_is_found(repo: Path) -> None:
    run_id = _run(repo, 1, "elsewhere.py")
    scratch = repo / "scratch" / "warp" / run_id
    scratch.mkdir(parents=True)
    _build(repo)
    assert run_id not in lookup.candidates(repo, [PATH])
    marker = render_marker(CommitRequest(chunks=(ChunkCommit(id="C", title="t", paths=(PATH,)),), version=1))
    (scratch / "commit-request.txt").write_text(f"{marker}\n", encoding="utf-8")
    assert run_id in lookup.candidates(repo, [PATH])


def test_a_callers_own_clock_is_answered_by_the_full_scan(repo: Path) -> None:
    run_id = "warp-x-20260101T000000-000001"  # past the token TTL by the wall clock, fresh at `now`
    home = repo / "state" / "warp" / run_id
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(json.dumps({"rows": [{"writes": [PATH]}]}), encoding="utf-8")
    halted_run._write(home, {"status": "halted", "run_artifacts": {"withheld": {PATH: "left in tree"}}})
    _build(repo)
    now = calendar.timegm((2026, 1, 1, 0, 1, 0)) + 0.0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(halted_hold_release, "stale_release", lambda *a, **k: None)
        assert wrd.halted_run_write_claims(repo, [PATH], exclude_run=None, now=now) == {PATH: [run_id]}


def test_a_recent_question_does_not_hide_an_old_resumed_run_from_a_later_one(repo: Path) -> None:
    run_id = "warp-x-20260101T000000-000002"
    home = repo / "state" / "warp" / run_id
    home.mkdir(parents=True)
    (home / "manifest.json").write_text(json.dumps({"rows": [{"writes": [PATH]}]}), encoding="utf-8")
    (home / "kept.json").write_text(json.dumps({"chunks": {"C1": {"paths": {PATH: "0" * 40}}}}), encoding="utf-8")
    halted_run._write(home, {"status": "halted", "run_artifacts": {"withheld": {PATH: "left in tree"}}})
    _build(repo)
    halted_run._write(home, {"status": "resumed", "run_artifacts": {"withheld": {PATH: "left in tree"}}})
    with halted_hold_release.release_scope():
        assert _claims(repo) == {}
        assert hp._resumed_holder(repo, ASKER, PATH) == run_id
