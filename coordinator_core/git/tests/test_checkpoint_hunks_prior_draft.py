"""checkpoint_hunks: a refire over a carried prior draft attributes its readable paths; an unreadable path withholds only itself."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.testing import git_setup
from coordinator_core.git import git_objects
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import family_credit, own_hunk_stage, peer_hunk_gate, run_credit, run_hunk_claims, run_write_prints
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
MSG = "checkpoint(wave 1): 1 row — C4\n\nCheckpoint-Plan: docs/plans/p.md\nCheckpoint-Base: abc1234\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, env={**os.environ, **_ENV}, **no_console_creationflags())


def _blob(root: Path, sha: str) -> bytes:
    got = git_objects.read_object(resolve_git_common_dir(root), sha)
    assert got is not None
    return got[1]


def _prior_draft_repo(tmp_path: Path) -> Path:
    """Three tracked files plus one new file, all dirty before the refire; `gone.py` is deleted from the worktree."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for name in ("a.py", "b.py", "gone.py"):
        (root / name).write_bytes(b"one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    (root / "a.py").write_bytes(b"one\ntwo\n")
    (root / "b.py").write_bytes(b"one\ntwo\n")
    (root / "gone.py").unlink()
    (root / "new.py").write_bytes(b"fresh\n")
    return root


def _credit(monkeypatch: pytest.MonkeyPatch, credited: set[str]) -> None:
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(run_credit, "credited_writes", lambda root, run_id: frozenset(credited))
    monkeypatch.setattr(run_write_prints, "read", lambda root, run_id: {})
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks",
        lambda root, run_id, path, hunks, holders, **kw: run_hunk_claims.HunkSplit(own=list(hunks), overlapping={}, unattributed=[]),
    )


def test_read_diff_each_refuses_only_the_unreadable_path(tmp_path: Path) -> None:
    root = _prior_draft_repo(tmp_path)
    diffs, refused = own_hunk_stage.read_diff_each(root, ["a.py", "gone.py", "b.py"])
    assert sorted(diffs) == ["a.py", "b.py"]
    assert list(refused) == ["gone.py"]
    with pytest.raises(own_hunk_stage.OwnHunkRefused):
        own_hunk_stage.read_diff(root, ["a.py", "gone.py"])


def test_prior_draft_commits_readable_paths_and_withholds_only_the_unreadable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _prior_draft_repo(tmp_path)
    _credit(monkeypatch, {"a.py", "b.py", "gone.py"})
    why: dict = {}
    blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py", "gone.py", "new.py"], MSG, why)
    assert withheld == ["gone.py"]
    assert why["gone.py"] == "diff unreadable"
    assert "a.py" not in why and "b.py" not in why
    assert "a.py" not in withheld and "b.py" not in withheld


def test_all_readable_prior_draft_withholds_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _credit(monkeypatch, {"a.py", "b.py"})
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, {})
    assert withheld == []


def test_uncredited_dirty_path_is_still_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _credit(monkeypatch, {"a.py"})
    monkeypatch.setattr(family_credit, "credit", lambda *a, **k: (frozenset(), {}))
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, why)
    assert "b.py" in withheld and "a.py" not in withheld
    assert why["b.py"] == ch.NO_PRINT_REASON


def _plan(root: Path, rows: dict[str, list[str]]) -> None:
    """A plan under `docs/plans/p.md` whose spine rows declare `rows` (`{id: writes}`)."""
    (root / "docs" / "plans").mkdir(parents=True)
    body = "\n".join(f"- id: {rid}\n  writes: [{', '.join(w)}]" for rid, w in rows.items())
    (root / "docs" / "plans" / "p.md").write_text(f"## Tasks\n\n```yaml plan-tasks\n{body}\n```\n", encoding="utf-8")


def _no_credit(monkeypatch: pytest.MonkeyPatch, peers: tuple = ()) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    _credit(monkeypatch, set())
    monkeypatch.setattr(family_credit, "credit", lambda *a, **k: (frozenset(), {}))
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: peers)


def test_carried_prior_draft_is_credited_when_only_this_chunk_declares_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py", "new.py"]})
    _no_credit(monkeypatch)
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py", "new.py"], MSG, why)
    assert withheld == [] and why == {}


def test_prior_draft_a_peer_run_names_is_not_credited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"]})
    _no_credit(monkeypatch, peers=("peer-run",))
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, why)
    assert withheld == ["a.py", "b.py"]
    assert why["a.py"] == ch.NO_PRINT_REASON


def test_prior_draft_another_row_also_declares_is_not_credited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"], "C9": ["b.py"]})
    _no_credit(monkeypatch)
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, {})
    assert withheld == ["b.py"]


def _printed(monkeypatch: pytest.MonkeyPatch, root: Path, paths: list[str], peers: tuple = ()) -> dict:
    """A run with no manifest baseline whose write prints are the worktree bytes of `paths` now; real `own_hunks`."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, kept_work

    prints = {p: kept_work.fingerprint(root, p) for p in paths}
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(run_credit, "credited_writes", lambda root, run_id: frozenset())
    monkeypatch.setattr(run_write_prints, "read", lambda root, run_id: prints)
    monkeypatch.setattr(family_credit, "credit", lambda *a, **k: (frozenset(), {}))
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: peers)
    monkeypatch.setattr(ch, "_apply_peer_recorded", lambda *a, **k: None)
    return prints


def test_a_printed_path_of_a_run_with_no_baseline_lands_when_it_matches_its_print(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"]})
    _printed(monkeypatch, root, ["a.py", "b.py"])
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, why)
    assert withheld == [] and why == {}


def test_a_printed_path_edited_after_its_print_is_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"]})
    _printed(monkeypatch, root, ["a.py", "b.py"])
    (root / "a.py").write_bytes(b"one\ntwo\nthree\n")
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, why)
    assert withheld == ["a.py"] and "a.py" in why


def test_a_printed_path_a_peer_run_holds_is_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"]})
    _printed(monkeypatch, root, ["a.py", "b.py"], peers=("peer-run",))
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, {})
    assert withheld == ["a.py", "b.py"]


def test_a_printed_path_another_row_also_declares_lands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py", "b.py"], "C9": ["b.py"]})
    _printed(monkeypatch, root, ["a.py", "b.py"])
    why: dict = {}
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, why)
    assert withheld == [] and why == {}


def test_a_printed_path_no_named_row_declares_is_withheld(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _prior_draft_repo(tmp_path)
    _plan(root, {"C4": ["a.py"], "C9": ["b.py"]})
    _printed(monkeypatch, root, ["a.py", "b.py"])
    _blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["a.py", "b.py"], MSG, {})
    assert withheld == ["b.py"]
