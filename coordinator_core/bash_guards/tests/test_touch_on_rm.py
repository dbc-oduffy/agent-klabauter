
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch_checks as dc
from coordinator_core.testing import git_setup
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.session.touch_record import (
    VERB_TOUCH,
    decode_line,
    iter_complete_lines,
    sink_path,
)
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_SESSION_ID = "c9-touch-on-rm-probe"


def _git(*args: str, cwd: str) -> None:
    git_setup.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )


def _init_repo(tmp_path) -> str:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    root = str(repo)
    _git("init", "-q", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "t", cwd=root)
    return root


def _touched_paths(root: str, session_id: str = _SESSION_ID) -> set:
    sink = sink_path(os.path.join(str(hub_for_common(Path(root) / ".git")), session_id))
    if not sink.exists():
        return set()
    raw = sink.read_bytes()
    return {
        decode_line(line).path
        for line in iter_complete_lines(raw)
        if decode_line(line).verb == VERB_TOUCH
    }


def test_bash_rm_of_clean_tracked_file_records_a_touch(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    target = os.path.join(root, "seed.txt")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("seed\n")
    _git("add", "seed.txt", cwd=root)
    _git("commit", "-qm", "seed", cwd=root)

    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "rm seed.txt", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None, f"a clean, committed, non-recursive rm must be ALLOWED: {verdict}"
    assert "seed.txt" in _touched_paths(root), (
        "check_destructive_rm allowed the rm but recorded no TOUCH for the "
        "path it just let through"
    )


def test_git_rm_of_clean_tracked_file_records_a_touch(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    target = os.path.join(root, "tracked.txt")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("tracked\n")
    _git("add", "tracked.txt", cwd=root)
    _git("commit", "-qm", "tracked", cwd=root)

    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm tracked.txt", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None, f"git rm is treated as git-recoverable and stays ALLOWED: {verdict}"
    assert "tracked.txt" in _touched_paths(root), (
        "the `git rm` leg (staged removal, skipped by the deny ladder) must "
        "still record a TOUCH for what it actually removes"
    )


def _seed_tree(root: str) -> None:
    os.makedirs(os.path.join(root, "d", "sub"))
    os.makedirs(os.path.join(root, "keep"))
    for rel in ("d/a.md", "d/b.md", "d/c.txt", "d/sub/e.md", "keep/k.md"):
        with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
            fh.write(rel + "\n")
    _git("add", ".", cwd=root)
    _git("commit", "-qm", "seed", cwd=root)


def test_git_rm_of_directory_records_a_touch_per_tracked_file(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm -r d", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    touched = _touched_paths(root)
    assert {"d/a.md", "d/b.md", "d/c.txt", "d/sub/e.md"} <= touched
    assert "d" not in touched, "the directory token itself must not be recorded"
    assert "keep/k.md" not in touched


def test_git_rm_of_glob_records_a_touch_per_matched_file(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm d/*.md", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    touched = _touched_paths(root)
    assert {"d/a.md", "d/b.md"} <= touched
    assert "d/c.txt" not in touched
    assert "d/sub/e.md" not in touched, "a shell `*` does not cross `/`"
    assert "keep/k.md" not in touched


def test_git_rm_cached_directory_records_nothing(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm -r --cached d", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    assert _touched_paths(root) == set()


def test_scope_names_no_unknown_owner_for_own_git_rm_of_directory(tmp_path, monkeypatch):
    from coordinator_core.session.scope import compute_scope

    root = _init_repo(tmp_path)
    _seed_tree(root)
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm -r d", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    _git("rm", "-rq", "d", cwd=root)
    result = compute_scope(_SESSION_ID, cwd=root)
    deleted = {"d/a.md", "d/b.md", "d/c.txt", "d/sub/e.md"}
    assert deleted <= set(result.my_scope)
    assert not deleted & set(result.orphans)


def test_git_rm_pathspec_from_file_records_a_touch_per_tracked_file(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    with open(os.path.join(root, "list.txt"), "w", encoding="utf-8") as fh:
        fh.write("d/a.md\nd/sub\n")
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm -r --pathspec-from-file=list.txt", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    touched = _touched_paths(root)
    assert {"d/a.md", "d/sub/e.md"} <= touched
    assert not {"d/b.md", "d/c.txt", "keep/k.md", "list.txt"} & touched


def test_git_rm_pathspec_from_file_nul_separated_and_spaced_flag(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    with open(os.path.join(root, "list.bin"), "w", encoding="utf-8", newline="") as fh:
        fh.write("d/b.md\0d/c.txt\0")
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm --pathspec-from-file list.bin --pathspec-file-nul",
        session_id=_SESSION_ID,
        payload={},
    )
    assert verdict is None
    touched = _touched_paths(root)
    assert {"d/b.md", "d/c.txt"} <= touched
    assert not {"d/a.md", "keep/k.md", "list.bin"} & touched


def test_git_rm_cached_pathspec_from_file_records_nothing(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _seed_tree(root)
    with open(os.path.join(root, "list.txt"), "w", encoding="utf-8") as fh:
        fh.write("d/a.md\n")
    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm --cached --pathspec-from-file=list.txt",
        session_id=_SESSION_ID,
        payload={},
    )
    assert verdict is None
    assert _touched_paths(root) == set()


def test_git_rm_cached_does_not_touch_the_working_tree_copy(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    target = os.path.join(root, "cached.txt")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("cached\n")
    _git("add", "cached.txt", cwd=root)
    _git("commit", "-qm", "cached", cwd=root)

    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "git rm --cached cached.txt", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    assert "cached.txt" not in _touched_paths(root), (
        "`git rm --cached` never deletes the working-tree file -- it must "
        "not be recorded as removed"
    )


def test_denied_rm_records_no_touch(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    seed = os.path.join(root, "seed.txt")
    with open(seed, "w", encoding="utf-8") as fh:
        fh.write("seed\n")
    _git("add", "seed.txt", cwd=root)
    _git("commit", "-qm", "seed", cwd=root)

    work = os.path.join(root, "work")
    os.makedirs(work)
    dirty = os.path.join(work, "dirty.py")
    with open(dirty, "w", encoding="utf-8") as fh:
        fh.write("# uncommitted\n")

    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "rm -rf work", session_id=_SESSION_ID, payload={}
    )
    assert (
        verdict is not None
        and verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
    ), f"recursive rm over untracked work must be DENIED: {verdict}"
    assert _touched_paths(root) == set(), (
        "a DENIED rm must record no touch at all -- the target was never "
        "actually removed"
    )


def test_rm_does_not_touch_paths_it_did_not_target(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    for name in ("a.txt", "b.txt"):
        with open(os.path.join(root, name), "w", encoding="utf-8") as fh:
            fh.write(f"{name}\n")
    _git("add", "a.txt", "b.txt", cwd=root)
    _git("commit", "-qm", "seed", cwd=root)

    monkeypatch.chdir(root)
    verdict = _enveloped(dc.check_destructive_rm)(
        "rm a.txt", session_id=_SESSION_ID, payload={}
    )
    assert verdict is None
    touched = _touched_paths(root)
    assert "a.txt" in touched
    assert "b.txt" not in touched, (
        "a.txt was rm'd, b.txt was not -- only the actually-removed path "
        "may get a touch"
    )
