"""
coordinator_core.ops.test_review_freeze_diff_worktree — worktree-mode
coverage for `review.freeze_diff` (coordinator_core/ops/review_freeze_diff.py),
added by docs/plans/2026-09-27-emitter-dag-terminal-commit-wake-digest.md
chunk C8 (§ Design D7's freeze bullet).

Range-mode behaviour is covered by test_review_freeze_diff.py and stays
untouched here; this file exercises only `worktree=True`.

Spec backlink: docs/plans/2026-09-27-emitter-dag-terminal-commit-wake-digest.md
"""
from __future__ import annotations

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup

import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.review_freeze_diff as review_freeze_diff
from coordinator_core.ops.review_freeze_diff import _handler, freeze_diff

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

DIFFS_SUBDIR = ("state", "review-trail", "diffs")


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _init_repo(repo: Path) -> None:
    _git(["init", "-q"], cwd=repo)
    _git(["config", "user.email", "test@example.com"], cwd=repo)
    _git(["config", "user.name", "Test Author"], cwd=repo)


def _commit(repo: Path, path: str, content: str, message: str) -> str:
    (repo / path).write_text(content)
    _git(["add", path], cwd=repo)
    cp = _git(["commit", "-q", "-m", message], cwd=repo)
    assert cp.returncode == 0, f"setup commit failed: {cp.stderr!r}"
    return _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()


def _diffs_dir(repo: Path) -> Path:
    d = repo
    for part in DIFFS_SUBDIR:
        d = d / part
    return d


def _index_bytes(repo: Path) -> bytes:
    return (repo / ".git" / "index").read_bytes()


# ---------------------------------------------------------------------------
# AC7 — base-to-worktree freeze over tracked + untracked declared paths.
# ---------------------------------------------------------------------------


def test_freezes_utf8_diff_independent_of_windows_code_page(tmp_path):
    _init_repo(tmp_path)
    base = _commit(tmp_path, "quote.txt", "original\n", "base")
    change = "typographic quote \u201d\n".encode("utf-8")
    (tmp_path / "quote.txt").write_bytes(change)
    result = freeze_diff(tmp_path, base, "utf8-diff", ["quote.txt"], worktree=True)
    assert result["error"] is None
    assert b"+" + change in (_diffs_dir(tmp_path) / "utf8-diff.diff").read_bytes()


def test_worktree_freeze_covers_modified_tracked_and_new_untracked_paths(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")

    # Modify the tracked file in the worktree, without committing.
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")
    # A brand-new file, never added or committed -- genuinely untracked.
    (tmp_path / "untracked.txt").write_text("brand new content\n")

    result = freeze_diff(
        tmp_path,
        base,
        "worktree-1",
        paths=["tracked.txt", "untracked.txt"],
        worktree=True,
    )

    assert result["error"] is None, result["error"]
    diff_text = Path(result["diff_path"]).read_text()
    assert "line two" in diff_text
    assert "tracked.txt" in diff_text
    assert "brand new content" in diff_text
    assert "untracked.txt" in diff_text
    assert "new file mode" in diff_text
    assert result["head_sha"] == f"{base} worktree"
    assert Path(result["head_sha_path"]).read_text().strip() == f"{base} worktree"


def test_worktree_refreeze_of_a_crlf_file_is_unchanged_not_a_collision(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "seed.txt", "seed\n", "seed")
    (tmp_path / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")

    first = freeze_diff(tmp_path, base, "crlf-refreeze", paths=["crlf.txt"], worktree=True)
    second = freeze_diff(tmp_path, base, "crlf-refreeze", paths=["crlf.txt"], worktree=True)

    assert first["error"] is None, first["error"]
    assert second["error"] is None, second["error"]


def test_worktree_freeze_spawns_git_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")
    (tmp_path / "untracked.txt").write_text("brand new content\n")

    diff_calls = []
    real_git = review_freeze_diff._git

    def _counting_git(args, **kwargs):
        if "diff" in args[:2]:
            diff_calls.append(list(args))
        return real_git(args, **kwargs)

    monkeypatch.setattr(review_freeze_diff, "_git", _counting_git)

    result = freeze_diff(
        tmp_path,
        base,
        "worktree-spawn",
        paths=["tracked.txt", "untracked.txt"],
        worktree=True,
    )

    assert result["error"] is None, result["error"]
    assert len(diff_calls) == 1, (
        f"expected exactly one 'git diff' spawn for the worktree freeze, got "
        f"{len(diff_calls)}: {diff_calls!r}"
    )
    assert diff_calls[0][0] == "--no-optional-locks", diff_calls[0]


def test_worktree_freeze_diff_never_takes_index_lock_against_a_held_lock(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")
    (tmp_path / ".git" / "index.lock").write_bytes(b"")
    before = _index_bytes(tmp_path)

    result = freeze_diff(tmp_path, base, "locked-index", paths=["tracked.txt"], worktree=True)

    assert result["error"] is None, result["error"]
    assert "line two" in Path(result["diff_path"]).read_text()
    assert _index_bytes(tmp_path) == before
    assert (tmp_path / ".git" / "index.lock").exists()


def test_worktree_freeze_leaves_git_index_byte_identical(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")
    (tmp_path / "untracked.txt").write_text("brand new content\n")

    before = _index_bytes(tmp_path)

    result = freeze_diff(
        tmp_path,
        base,
        "worktree-index",
        paths=["tracked.txt", "untracked.txt"],
        worktree=True,
    )

    assert result["error"] is None, result["error"]
    after = _index_bytes(tmp_path)
    assert after == before, "worktree freeze must never touch .git/index"

    # untracked.txt must still show as untracked -- never staged.
    status = _git(["status", "--porcelain", "--", "untracked.txt"], cwd=tmp_path).stdout
    assert status.strip().startswith("??"), f"unexpected status: {status!r}"


def test_worktree_freeze_requires_non_empty_paths(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "a.txt", "line one\n", "add a.txt")

    result = freeze_diff(tmp_path, base, "no-paths", paths=None, worktree=True)

    assert result["error"] is not None
    assert not _diffs_dir(tmp_path).exists()


def test_worktree_freeze_requires_a_base(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "a.txt", "line one\n", "add a.txt")

    result = freeze_diff(tmp_path, "", "no-base", paths=["a.txt"], worktree=True)

    assert result["error"] is not None
    assert not _diffs_dir(tmp_path).exists()


def test_worktree_freeze_unmodified_declared_path_is_reported_not_refused(
    tmp_path: Path,
) -> None:
    # The declared set is a ceiling: an untouched declared path must not
    # refuse the freeze of the declared paths that did change.
    _init_repo(tmp_path)
    base = _commit(tmp_path, "unmodified.txt", "same\n", "add unmodified.txt")
    (tmp_path / "changed.txt").write_text("v1\n")
    _git(["add", "changed.txt"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "add changed.txt"], cwd=tmp_path)
    base2 = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    (tmp_path / "changed.txt").write_text("v2\n")

    result = freeze_diff(
        tmp_path,
        base2,
        "unmod",
        paths=["unmodified.txt", "changed.txt"],
        worktree=True,
    )

    assert result["error"] is None
    assert result["uncovered_paths"] == ["unmodified.txt"]
    assert "changed.txt" in Path(result["diff_path"]).read_text(encoding="utf-8")
    assert not result["empty"]
    assert base  # keep the first commit sha referenced for clarity


def test_worktree_freeze_undeclared_path_peer_commit_stays_out(tmp_path: Path) -> None:
    # A peer commit to an UNDECLARED path after base must not leak into a
    # worktree freeze restricted to a different declared path (mirrors
    # test_pathspec_narrows_output's range-mode pin).
    _init_repo(tmp_path)
    base = _commit(tmp_path, "declared.txt", "v1\n", "add declared.txt")
    (tmp_path / "declared.txt").write_text("v2\n")

    # A peer's commit to an undeclared path, landing after base.
    (tmp_path / "peer.txt").write_text("peer content\n")
    _git(["add", "peer.txt"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "peer commit to an undeclared path"], cwd=tmp_path)

    result = freeze_diff(tmp_path, base, "peer-excluded", paths=["declared.txt"], worktree=True)

    assert result["error"] is None, result["error"]
    diff_text = Path(result["diff_path"]).read_text()
    assert "declared.txt" in diff_text
    assert "peer.txt" not in diff_text
    assert "peer content" not in diff_text


def test_worktree_freeze_is_exactly_the_declared_changes_amid_peer_activity(
    tmp_path: Path,
) -> None:
    # The execute-review shape: the run's rows land uncommitted (one modified,
    # one brand new) while a peer both edits an undeclared file in the
    # worktree and commits another after base. Only the declared changes may
    # appear, and none of them may be dropped.
    _init_repo(tmp_path)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "queue").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "plan.md").write_text("plan v1\n")
    (tmp_path / "state" / "queue" / "peer-edited.yaml").write_text("peer v1\n")
    (tmp_path / "state" / "queue" / "peer-committed.yaml").write_text("pc v1\n")
    _git(["add", "-A"], cwd=tmp_path)
    assert _git(["commit", "-q", "-m", "base"], cwd=tmp_path).returncode == 0
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()

    (tmp_path / "state" / "queue" / "peer-committed.yaml").write_text("pc v2\n")
    _git(["add", "state/queue/peer-committed.yaml"], cwd=tmp_path)
    assert _git(["commit", "-q", "-m", "peer commit"], cwd=tmp_path).returncode == 0

    (tmp_path / "docs" / "plans" / "plan.md").write_text("plan v2 declared edit\n")
    (tmp_path / "docs" / "plans" / "new-plan.md").write_text("declared untracked\n")
    (tmp_path / "state" / "queue" / "peer-edited.yaml").write_text("peer v2 edit\n")

    result = freeze_diff(
        tmp_path,
        base,
        "declared-amid-peers",
        paths=["docs/plans/plan.md", "docs/plans/new-plan.md"],
        worktree=True,
    )

    assert result["error"] is None, result["error"]
    diff_text = Path(result["diff_path"]).read_text()
    headers = sorted(
        line for line in diff_text.splitlines() if line.startswith("diff --git ")
    )
    assert headers == [
        "diff --git a/docs/plans/new-plan.md b/docs/plans/new-plan.md",
        "diff --git a/docs/plans/plan.md b/docs/plans/plan.md",
    ]
    assert "plan v2 declared edit" in diff_text
    assert "declared untracked" in diff_text
    assert "peer" not in diff_text and "pc v2" not in diff_text


def test_worktree_freeze_binary_untracked_file(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02")

    result = freeze_diff(
        tmp_path, base, "worktree-binary", paths=["tracked.txt", "bin.dat"], worktree=True
    )

    assert result["error"] is None, result["error"]
    diff_text = Path(result["diff_path"]).read_text()
    assert "Binary files /dev/null and b/bin.dat differ" in diff_text


def test_worktree_freeze_range_mode_stays_byte_identical(tmp_path: Path) -> None:
    # Range mode's own output must not shift with worktree mode landed
    # alongside it.
    _init_repo(tmp_path)
    sha1 = _commit(tmp_path, "a.txt", "line one\n", "add a.txt")
    sha2 = _commit(tmp_path, "a.txt", "line one\nline two\n", "extend a.txt")

    result = freeze_diff(tmp_path, f"{sha1}..{sha2}", "range-unaffected", paths=["a.txt"])

    assert result["error"] is None
    assert "line two" in Path(result["diff_path"]).read_text()


# ---------------------------------------------------------------------------
# JSON-RPC handler shape.
# ---------------------------------------------------------------------------


def test_handler_forwards_worktree_flag(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "line one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("line one\nline two\n")

    result = _handler(
        {
            "range": base,
            "slice_id": "handler-worktree",
            "paths": ["tracked.txt"],
            "worktree": True,
        },
        repo_root=tmp_path,
    )

    assert result["error"] is None, result["error"]
    assert result["head_sha"] == f"{base} worktree"


def test_handler_default_worktree_is_range_mode(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    sha1 = _commit(tmp_path, "a.txt", "line one\n", "add a.txt")
    sha2 = _commit(tmp_path, "a.txt", "line one\nline two\n", "extend a.txt")

    result = _handler(
        {"range": f"{sha1}..{sha2}", "slice_id": "handler-default"}, repo_root=tmp_path
    )

    assert result["error"] is None
    assert result["head_sha"] == sha2


def test_two_runs_in_one_repo_freeze_disjoint_artifacts_and_exclude_pre_base_rows(tmp_path):
    from coordinator_core.ops.review_mint.execute_review import prep_slice_id_for

    _init_repo(tmp_path)
    _commit(tmp_path, "seed.txt", "seed\n", "seed")
    (tmp_path / "pre.py").write_text("old = 1\n")
    _git(["add", "pre.py"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "row coded before the run base"], cwd=tmp_path)
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    (tmp_path / "a.py").write_text("a = 1\n")
    (tmp_path / "b.py").write_text("b = 1\n")

    sid_a = prep_slice_id_for("docs/plans/p.md", base, "run-a")
    sid_b = prep_slice_id_for("docs/plans/p.md", base, "run-b")
    ra = freeze_diff(tmp_path, base, sid_a, ["a.py"], worktree=True)
    rb = freeze_diff(tmp_path, base, sid_b, ["b.py"], worktree=True)

    assert ra["error"] is None and rb["error"] is None
    assert ra["diff_path"] != rb["diff_path"]
    text_a, text_b = Path(ra["diff_path"]).read_text(), Path(rb["diff_path"]).read_text()
    assert "b/a.py" in text_a and "b/b.py" not in text_a
    assert "b/b.py" in text_b and "b/a.py" not in text_b
    assert "pre.py" not in text_a + text_b


def test_worktree_freeze_registers_diff_files_as_review_targets_and_nothing_else(
    tmp_path: Path, monkeypatch
) -> None:
    """A directory pathspec registers the files the frozen diff holds, never the
    directory, and a file outside the diff stays unregistered (guard equality)."""
    from coordinator_core.write_guards import block_confined_agent_write as guard

    _init_repo(tmp_path)
    (tmp_path / "pkg").mkdir()
    _commit(tmp_path, "pkg/b.py", "b = 1\n", "add b")
    base = _commit(tmp_path, "pkg/a.py", "a = 1\n", "add a")
    _commit(tmp_path, "other.py", "o = 1\n", "add other")
    (tmp_path / "pkg" / "a.py").write_text("a = 2\n")
    (tmp_path / "pkg" / "b.py").write_text("b = 2\n")
    (tmp_path / "other.py").write_text("o = 2\n")
    monkeypatch.setattr(review_freeze_diff, "resolve_session_id", lambda: "sess-freeze-1")

    result = freeze_diff(tmp_path, base, "w-reg", paths=["pkg"], worktree=True)

    assert result["error"] is None, result["error"]
    targets = session_dir_for(tmp_path / ".git", "sess-freeze-1") /"review-targets.txt"
    assert set(targets.read_text().split()) == {"pkg/a.py", "pkg/b.py"}
    for rel, admitted in (("pkg/b.py", True), ("other.py", False)):
        candidate = Path(guard.casefold_path(str(tmp_path / rel)))
        assert guard._is_registered_review_target(str(tmp_path), "sess-freeze-1", candidate) is admitted


def test_bracketed_tracked_and_untracked_paths_reach_the_frozen_diff(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    seg = repo / "api" / "[entityId]"
    seg.mkdir(parents=True)
    (seg / "route.ts").write_text("v1\n")
    (repo / "seed.txt").write_text("s\n")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    base = _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    (seg / "route.ts").write_text("v2\n")
    new = repo / "api" / "[slug]"
    new.mkdir()
    (new / "route.ts").write_text("new\n")

    result = freeze_diff(
        repo, base, "bracket-slice",
        paths=["api/[entityId]/route.ts", "api/[slug]/route.ts"], worktree=True,
    )

    assert result["error"] is None, result
    assert result["uncovered_paths"] == []
    diff = Path(result["diff_path"]).read_text(encoding="utf-8")
    assert "diff --git a/api/[entityId]/route.ts b/api/[entityId]/route.ts" in diff
    assert "diff --git a/api/[slug]/route.ts b/api/[slug]/route.ts" in diff


def test_glob_pathspecs_still_expand_in_a_worktree_freeze(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    base = _commit(repo, "a.py", "1\n", "seed")
    (repo / "a.py").write_text("2\n")
    result = freeze_diff(repo, base, "glob-slice", paths=["*.py"], worktree=True)
    assert result["error"] is None, result
    assert "diff --git a/a.py" in Path(result["diff_path"]).read_text(encoding="utf-8")


def test_refired_prep_freeze_shelves_its_own_earlier_attempt(tmp_path):
    from coordinator_core.ops.review_mint.execute_review import prep_slice_id_for

    _init_repo(tmp_path)
    _commit(tmp_path, "seed.txt", "seed\n", "seed")
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    sid = prep_slice_id_for("manifest", base, "ask-run")
    (tmp_path / "a.py").write_text("a = 1\n")
    first = freeze_diff(tmp_path, base, sid, ["a.py"], worktree=True)
    (tmp_path / "a.py").write_text("a = 2\n")
    second = freeze_diff(tmp_path, base, sid, ["a.py"], worktree=True)

    assert first["error"] is None and second["error"] is None
    diffs = Path(second["diff_path"]).parent
    assert "a = 2" in Path(second["diff_path"]).read_text()
    assert "a = 1" in (diffs / f"{sid}.attempt1.diff").read_text()


def test_refired_partitioned_prep_freeze_shelves_its_own_earlier_attempt(tmp_path):
    _init_repo(tmp_path)
    _commit(tmp_path, "seed.txt", "seed\n", "seed")
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    sid = f"manifest-ask-run-{base[:12]}-prep-1"
    (tmp_path / "a.py").write_text("a = 1\n")
    first = freeze_diff(tmp_path, base, sid, ["a.py"], worktree=True)
    (tmp_path / "a.py").write_text("a = 2\n")
    second = freeze_diff(tmp_path, base, sid, ["a.py"], worktree=True)

    assert first["error"] is None and second["error"] is None, second
    diffs = Path(second["diff_path"]).parent
    assert "a = 2" in Path(second["diff_path"]).read_text()
    assert "a = 1" in (diffs / f"{sid}.attempt1.diff").read_text()


def test_prep_lookalike_slice_id_collision_still_refuses(tmp_path):
    _init_repo(tmp_path)
    _commit(tmp_path, "seed.txt", "seed\n", "seed")
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    (tmp_path / "a.py").write_text("a = 1\n")
    freeze_diff(tmp_path, base, "x-prep-1b", ["a.py"], worktree=True)
    (tmp_path / "a.py").write_text("a = 2\n")
    assert "already names a frozen diff" in freeze_diff(tmp_path, base, "x-prep-1b", ["a.py"], worktree=True)["error"]


def test_non_prep_slice_id_collision_still_refuses(tmp_path):
    _init_repo(tmp_path)
    _commit(tmp_path, "seed.txt", "seed\n", "seed")
    base = _git(["rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()
    (tmp_path / "a.py").write_text("a = 1\n")
    freeze_diff(tmp_path, base, "generic", ["a.py"], worktree=True)
    (tmp_path / "a.py").write_text("a = 2\n")
    assert "already names a frozen diff" in freeze_diff(tmp_path, base, "generic", ["a.py"], worktree=True)["error"]


def test_repeated_worktree_freezes_parse_the_index_once_until_it_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    base = _commit(tmp_path, "tracked.txt", "one\n", "add tracked.txt")
    (tmp_path / "tracked.txt").write_text("one\ntwo\n")

    parses = []
    real_parse = review_freeze_diff.parse_index_stat

    def _counting_parse(repo):
        parses.append(repo)
        return real_parse(repo)

    monkeypatch.setattr(review_freeze_diff, "parse_index_stat", _counting_parse)
    review_freeze_diff._INDEX_SNAPSHOT.set(None)

    for n in range(3):
        r = freeze_diff(tmp_path, base, f"slice-{n}", ["tracked.txt", "nope.txt"], worktree=True)
        assert r["error"] is None, r["error"]
    assert len(parses) == 1, f"index parsed {len(parses)}x across 3 freezes"

    # Other side: a replaced index (git renames a new file in) must re-parse.
    _commit(tmp_path, "other.txt", "x\n", "add other.txt")
    freeze_diff(tmp_path, base, "slice-after", ["tracked.txt"], worktree=True)
    assert len(parses) == 2


def test_diff_targets_batch_writes_every_slice_registration_in_one_targets_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(review_freeze_diff, "resolve_session_id", lambda: "sess-batch")
    monkeypatch.setattr(review_freeze_diff, "targets_add", lambda root, sid, paths: calls.append((sid, list(paths))))
    diff_a = "diff --git a/z.py b/z.py\n--- a/z.py\n+++ b/z.py\n@@ -1 +1 @@\n-a\n+b\n"
    diff_b = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"

    with review_freeze_diff.diff_targets_batch(tmp_path):
        review_freeze_diff.register_diff_targets(tmp_path, diff_a)
        review_freeze_diff.register_diff_targets(tmp_path, diff_b)
        assert calls == [], "queued registrations are not written before the scope exits"
    assert calls == [("sess-batch", ["z.py", "a.py"])]

    # Other side: outside the scope each registration is its own targets_add.
    calls.clear()
    review_freeze_diff.register_diff_targets(tmp_path, diff_a)
    review_freeze_diff.register_diff_targets(tmp_path, diff_b)
    assert calls == [("sess-batch", ["z.py"]), ("sess-batch", ["a.py"])]


def test_diff_targets_batch_still_registers_when_the_body_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(review_freeze_diff, "resolve_session_id", lambda: "sess-batch")
    monkeypatch.setattr(review_freeze_diff, "targets_add", lambda root, sid, paths: calls.append(list(paths)))
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"

    with pytest.raises(RuntimeError):
        with review_freeze_diff.diff_targets_batch(tmp_path):
            review_freeze_diff.register_diff_targets(tmp_path, diff)
            raise RuntimeError("boom")
    assert calls == [["a.py"]]
