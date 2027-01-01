"""The deleters without a keep-list case of their own, each over one listed and one unlisted aged run."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops import cache_caps, kept_runs
from coordinator_core.ops.ceremony import tail_ops
from coordinator_core.ops.dispatch_emit import launcher_staged_twin, run_token
from coordinator_core.session import scope

_KEPT = "warp-2026-01-02-thing-aaaaaa-20260102T000000-bbb111"
_GONE = "warp-2026-01-02-other-cccccc-20260102T000000-ddd222"
_KEPT_SID = "11111111-2222-3333-4444-555555555555"
_GONE_SID = "99999999-2222-3333-4444-555555555555"
_LISTS = {
    "full id": json.dumps({"runs": [_KEPT]}),
    "short ending": json.dumps({"runs": ["bbb111"]}),
    "malformed": "{not json",
}


def _write(path: Path, text: str = "{}", age_days: float = 60) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture(params=sorted(_LISTS))
def listed(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: str) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.setattr(kept_runs, "_registry_repo_roots", lambda: [str(root)])
    for run in (_KEPT, _GONE):
        _write(root / "state" / "warp" / run / "run.json")
    hub = root / ".coordinator-local" / "coordinator-sessions"
    for sid, run in ((_KEPT_SID, _KEPT), (_GONE_SID, _GONE)):
        _write(hub / sid / "runs.txt", run)
    _write(root / ".coordinator-local" / "kept-runs.json", _LISTS[listed])
    return root


def _check(kept: Path, gone: Path, listed: str) -> None:
    assert kept.exists()
    assert gone.exists() is (listed == "malformed")


def test_staged_twin_sweep(repo: Path, listed: str) -> None:
    twins = [
        _write(repo / "scratch" / "warp" / f"{run}.staged-{'a' * 64}.workflow.mjs", "x") for run in (_KEPT, _GONE)
    ]
    for run in (_KEPT, _GONE):
        (repo / "state" / "warp" / run / "run.json").unlink()
    launcher_staged_twin.sweep_expired_twins(repo)
    _check(*twins, listed)


def test_run_token_sweeps(repo: Path, listed: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "records"
    monkeypatch.setattr(run_token, "engine_record_dir", lambda _root: home)
    for sub, sweep in (
        (run_token._ESCROW, run_token.sweep_expired_escrows),
        (run_token._SPENT, run_token.sweep_expired_receipts),
    ):
        files = [_write(home / run_token._DIR / sub / f"{run}.json") for run in (_KEPT, _GONE)]
        sweep(repo)
        _check(*files, listed)


def test_legacy_token_reap(repo: Path, listed: str) -> None:
    folder = repo / ".git" / "tokens"
    files = [_write(folder / f"{run}.json") for run in (_KEPT, _GONE)]
    run_token._bounded_glob(folder, 5000, reap=True)
    _check(*files, listed)


def test_session_end_leaves_a_kept_runs_session(repo: Path, listed: str) -> None:
    hub = repo / ".coordinator-local" / "coordinator-sessions"
    for sid in (_KEPT_SID, _GONE_SID):
        assert scope.archive(sid, str(repo))
    _check(hub / _KEPT_SID, hub / _GONE_SID, listed)


def test_ceremony_archive_leaves_a_kept_runs_session(
    repo: Path, listed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = repo / ".coordinator-local" / "coordinator-sessions"
    monkeypatch.setattr(tail_ops, "_sessions_dir", lambda _common: hub)
    results = [tail_ops.cs_archive(repo / ".git", sid) for sid in (_KEPT_SID, _GONE_SID)]
    assert results[0]["skipped"] and not results[0]["acted"]
    _check(hub / _KEPT_SID, hub / _GONE_SID, listed)


def test_disk_budget_leaves_a_kept_runs_transcripts(repo: Path, listed: str, tmp_path: Path) -> None:
    lib = str(Path(__file__).resolve().parents[3] / "coordinator" / "lib")
    sys.path.insert(0, lib)
    try:
        import disk_budget
        import disk_budget_projects  # noqa: F401  -- the sweep imports it by bare name
    finally:
        sys.path.remove(lib)
    from coordinator_core.ops.discover_working_repos import encode_projects_dir_name

    roots = disk_budget.resolve_roots(home=tmp_path / "home")
    folder = Path(roots.projects) / encode_projects_dir_name(str(repo))
    row = json.dumps({"type": "user", "cwd": str(repo)})
    files = [_write(folder / f"{sid}.jsonl", row) for sid in (_KEPT_SID, _GONE_SID)]
    disk_budget.prune_projects(disk_budget.Policy(), time.monotonic() + 30, roots=roots)
    _check(*files, listed)


def test_run_scratch_sweep_leaves_a_kept_runs_claim(repo: Path, listed: str, tmp_path: Path) -> None:
    kind = tmp_path / "scratch" / "repo" / "legs"
    claims = [kind / f"{run}.20260102T000000Z.999999" for run in (_KEPT, _GONE)]
    for claim in claims:
        _write(claim / "x.txt", "x")
        stamp = time.time() - 60 * 86400
        os.utime(claim, (stamp, stamp))
    run_scratch.sweep_kind(kind, keep=0)
    assert claims[0].exists() is (listed != "malformed")
    assert not claims[1].exists()


def test_cache_caps_leave_a_kept_runs_session_files(repo: Path, listed: str, tmp_path: Path) -> None:
    home = tmp_path / "claude"
    files = [_write(home / "todos" / f"{sid}-agent-{sid}.json") for sid in (_KEPT_SID, _GONE_SID)]
    cache_caps.apply_caps(
        claude_home=home, settings_home=tmp_path / "settings", get=lambda _key: None, warm_roots=[],
        classes=[c for c in cache_caps.CACHE_CLASSES if c.name == "todos"],
    )
    _check(*files, listed)
