"""sidecar_reap covers every regular file under a dead session's share dir and under dispatch-reports."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path

from coordinator_core.review_trail.sweep_tombstone import swept_sidecars
from coordinator_core.sidecar_reap import reap_stale_sidecars

OLD = time.time() - 40 * 86400
HOME = ".coordinator-local/subagent-share"


def _file(repo: Path, rel: str, body: str = "x", age: float = OLD) -> Path:
    path = repo / HOME / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.utime(path, (age, age))
    return path


def _reap(repo: Path, live=()) -> int:
    return reap_stale_sidecars(str(repo), lambda sid, cwd=None: sid in live, out=io.StringIO())


def test_nested_and_non_md_files_of_a_dead_old_session_are_reaped_and_dirs_pruned(tmp_path: Path) -> None:
    flat = _file(tmp_path, "dead/top.md", "---\nstatus: complete\n---\n")
    blob = _file(tmp_path, "dead/sub/deep/data.json")
    log = _file(tmp_path, "dead/run.log")
    assert _reap(tmp_path) == 0
    assert not any(p.exists() for p in (flat, blob, log))
    assert not (tmp_path / HOME / "dead" / "sub").exists()
    assert {r["path"] for r in swept_sidecars(str(tmp_path), "dead")} == {
        f"{HOME}/dead/top.md", f"{HOME}/dead/sub/deep/data.json", f"{HOME}/dead/run.log",
    }


def test_a_live_session_and_a_young_file_keep_nested_and_non_md_files(tmp_path: Path) -> None:
    live_nested = _file(tmp_path, "live/sub/data.json")
    young = _file(tmp_path, "dead/sub/fresh.json", age=time.time())
    old = _file(tmp_path, "dead/sub/stale.json")
    _reap(tmp_path, live=("live",))
    assert live_nested.exists() and young.exists()
    assert not old.exists()


def test_a_blocked_md_is_kept_and_its_directory_stays(tmp_path: Path) -> None:
    blocked = _file(tmp_path, "dead/sub/note.md", "---\nstatus: blocked\n---\n")
    sibling = _file(tmp_path, "dead/sub/data.json")
    _reap(tmp_path)
    assert blocked.exists() and not sibling.exists()


def test_a_non_md_file_is_never_opened_for_status(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core import sidecar_reap

    _file(tmp_path, "dead/sub/data.json", "---\nstatus: blocked\n---\n")

    def _boom(*a, **k):
        raise AssertionError("fm_field opened a non-.md file")

    monkeypatch.setattr(sidecar_reap, "fm_field", _boom)
    _reap(tmp_path)
    assert not (tmp_path / HOME / "dead" / "sub" / "data.json").exists()


def test_dispatch_reports_subdir_is_reaped_whole_only_when_its_newest_file_is_old(tmp_path: Path) -> None:
    stale = [_file(tmp_path, "dispatch-reports/plan-old/C1.md"), _file(tmp_path, "dispatch-reports/plan-old/x/C2.txt")]
    mixed = [
        _file(tmp_path, "dispatch-reports/plan-live/C1.md"),
        _file(tmp_path, "dispatch-reports/plan-live/C2.md", age=time.time()),
    ]
    _reap(tmp_path)
    assert not any(p.exists() for p in stale)
    assert not (tmp_path / HOME / "dispatch-reports" / "plan-old").exists()
    assert all(p.exists() for p in mixed)
    assert (tmp_path / HOME / "dispatch-reports").is_dir()


def test_dispatch_reports_blocked_md_is_kept_with_its_old_siblings_reaped(tmp_path: Path) -> None:
    blocked = _file(tmp_path, "dispatch-reports/plan-b/C1.md", "---\nstatus: thrashing\n---\n")
    other = _file(tmp_path, "dispatch-reports/plan-b/C2.md", "---\nstatus: complete\n---\n")
    _reap(tmp_path)
    assert blocked.exists() and not other.exists()


def test_dry_run_counts_non_md_and_nested_files_and_deletes_nothing(tmp_path: Path) -> None:
    nested = _file(tmp_path, "dead/sub/data.json")
    out = io.StringIO()
    rc = reap_stale_sidecars(str(tmp_path), lambda sid, cwd=None: False, dry_run=True, out=out)
    assert rc == 0 and nested.exists()
    assert "1 stale subagent-share sidecar(s) would be reaped (dry-run)" in out.getvalue()
