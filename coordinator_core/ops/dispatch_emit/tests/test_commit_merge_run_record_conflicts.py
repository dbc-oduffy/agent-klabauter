"""dispatch.commit_merge resolves run-record-only conflicts and dirty run records; every other path refuses as before."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import merge_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
from coordinator_core.session.record_homes import home_rel
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _halted(run: int) -> str:
    return f"{home_rel('warp')}/r{run}/halted.json"


def _plan(run: int) -> str:
    return f"docs/plans/p{run}.md"


def _record(run: int, reason: str, at: str, **extra) -> str:
    record = {"halted": "2026-12-11", "reason": reason, "halted_at": at, HALT_PLAN_FIELD: _plan(run), **extra}
    return json.dumps(record, indent=2, sort_keys=True) + "\n"


def _base(run: int) -> str:
    return _record(run, "C4 halted", "2026-12-11T00:00:00+00:00")


def _superseded(run: int) -> str:
    return _record(run, "C4 never started", "2026-12-11T01:00:00+00:00", status="superseded", superseded_by="02506c")


def _done(run: int) -> str:
    return _record(run, "C4 is done", "2026-12-11T02:00:00+00:00")


def _local_dirt() -> str:
    """A local rewrite whose own ``history`` collides with the merged one, so a text fold cannot take it."""
    return _record(
        0, "resumed here", "2026-12-11T03:00:00+00:00", status="superseded",
        history=[{"halted": "2026-12-10", "reason": "earlier local halt"}],
    )


def _sides(run: int, superseded_is_ours: bool) -> tuple:
    local = (_superseded(run), "# plan, superseded\n")
    origin = (_done(run), "# plan, done\n")
    return (local, origin) if superseded_is_ours else (origin, local)


def _build(tmp_path: Path, runs: int = 1, superseded_is_ours: bool = True, extra_conflict: bool = False):
    """Diverged ``main``/``theirs``, both rewriting each run's halted.json and plan; returns ``(root, params)``."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], root)
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        _git(["config", key, value], root)
    for run in range(runs):
        _write(root, _halted(run), _base(run))
        _write(root, _plan(run), "# plan\n")
    _write(root, "src.txt", "base\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "base"], root)
    for branch, side in (("theirs", 1), ("main", 0)):
        _git(["checkout", "-q", *(["-b"] if branch == "theirs" else []), branch], root)
        for run in range(runs):
            record, plan = _sides(run, superseded_is_ours)[side]
            _write(root, _halted(run), record)
            _write(root, _plan(run), plan)
        if extra_conflict:
            _write(root, "src.txt", f"{branch}\n")
        _git(["add", "-A"], root)
        _git(["commit", "-q", "-m", branch], root)
    params = {
        "theirs_ref": "theirs",
        "resolved_dir": ".",
        "conflicted": [],
        "message": "Merge theirs into main",
        "expected_head": _head(root),
    }
    return root, params


def _call(root: Path, params: dict) -> dict:
    return merge_commit._handler(params, repo_root=root / ".git")


def _head(root: Path) -> str:
    return _git(["rev-parse", "HEAD"], root).strip()


def _paths(reply: dict) -> set:
    return {entry["path"] for entry in reply["run_records_resolved"]}


def test_run_record_only_conflicts_resolve_and_name_the_losing_blobs(tmp_path):
    root, params = _build(tmp_path)
    old = params["expected_head"]
    theirs = _git(["rev-parse", "theirs"], root).strip()

    out = _call(root, params)

    assert out["ok"] is True, out
    assert out["parents"] == [old, theirs]
    merged = json.loads(_git(["show", f"HEAD:{_halted(0)}"], root))
    assert merged["status"] == "superseded" and merged["reason"] == "C4 never started"
    assert [e["reason"] for e in merged["history"]] == ["C4 is done"]
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == "# plan, superseded\n"
    losers = {e["path"]: e["losing_blob"] for e in out["run_records_resolved"]}
    assert losers == {
        rel: _git(["rev-parse", f"theirs:{rel}"], root).strip() for rel in (_halted(0), _plan(0))
    }
    assert _git(["status", "--porcelain", "--untracked-files=no"], root) == ""
    assert list((root / ".git").glob("commit-merge-*")) == []


def test_result_bytes_are_identical_when_ours_and_theirs_are_swapped(tmp_path):
    results = []
    for name, superseded_is_ours in (("a", True), ("b", False)):
        root, params = _build(tmp_path / name, superseded_is_ours=superseded_is_ours)
        assert _call(root, params)["ok"] is True
        results.append([_git(["show", f"HEAD:{rel}"], root) for rel in (_halted(0), _plan(0))])
    assert results[0] == results[1]


@pytest.mark.parametrize("staged", [False, True])
def test_a_dirty_or_staged_local_run_record_is_resolved_not_refused(tmp_path, staged):
    root, params = _build(tmp_path)
    _write(root, _halted(0), _local_dirt())
    if staged:
        _git(["add", _halted(0)], root)

    out = _call(root, params)

    assert out["ok"] is True, out
    assert _halted(0) in _paths(out) and _halted(0) in out["synced"]["folded"]
    now = json.loads((root / _halted(0)).read_text(encoding="utf-8"))
    assert now["reason"] == "resumed here"
    assert {"earlier local halt", "C4 never started", "C4 is done"} <= {e["reason"] for e in now["history"]}
    index = _git(["show", f":{_halted(0)}"], root)
    assert json.loads(index) == now


@pytest.mark.parametrize("staged", [False, True])
def test_a_lost_cas_puts_the_dirty_record_and_its_index_entry_back(tmp_path, monkeypatch, staged):
    root, params = _build(tmp_path)
    local = _local_dirt()
    _write(root, _halted(0), local)
    if staged:
        _git(["add", _halted(0)], root)
    old, index = _head(root), _git(["ls-files", "-s"], root)
    real = merge_commit.run_git

    def lose_cas(args, **kw):
        if "update-ref" in args:
            return GitResult(returncode=1, stdout="", stderr="cannot lock ref", timed_out=False)
        return real(args, **kw)

    monkeypatch.setattr(merge_commit, "run_git", lose_cas)

    out = _call(root, params)

    assert out["refused"] == "head-moved", out
    assert _head(root) == old
    assert (root / _halted(0)).read_bytes() == local.encode()
    assert _git(["ls-files", "-s"], root) == index


def test_a_staged_record_edited_again_in_the_worktree_refuses_untouched(tmp_path):
    root, params = _build(tmp_path)
    _write(root, _halted(0), _local_dirt())
    _git(["add", _halted(0)], root)
    later = _record(0, "edited after staging", "2026-12-11T04:00:00+00:00")
    _write(root, _halted(0), later)
    old, index = _head(root), _git(["ls-files", "-s"], root)

    out = _call(root, params)

    assert out["refused"] == "dirty-target", out
    assert _head(root) == old and _git(["ls-files", "-s"], root) == index
    assert (root / _halted(0)).read_bytes() == later.encode()


def test_a_conflict_outside_the_run_record_set_still_refuses(tmp_path):
    root, params = _build(tmp_path, extra_conflict=True)
    old, index = _head(root), _git(["ls-files", "-s"], root)

    out = _call(root, params)

    assert out["ok"] is False and out["refused"] == "conflict-set-changed", out
    assert out["detail"] == {"new": sorted([_halted(0), _plan(0), "src.txt"]), "gone": []}
    assert _head(root) == old and _git(["ls-files", "-s"], root) == index


def test_a_caller_resolved_path_commits_beside_the_engine_resolved_records(tmp_path):
    root, params = _build(tmp_path, extra_conflict=True)
    _write(root, "resolved/src.txt", "caller\n")

    out = _call(root, {**params, "resolved_dir": "resolved", "conflicted": ["src.txt"]})

    assert out["ok"] is True, out
    assert _git(["show", "HEAD:src.txt"], root) == "caller\n"
    assert _paths(out) == {_halted(0), _plan(0)}


def test_spawn_count_is_independent_of_conflicted_run_record_count(tmp_path, monkeypatch):
    counts = []
    real = merge_commit.run_git
    for n in (1, 3):
        root, params = _build(tmp_path / f"n{n}", runs=n)
        calls: list = []

        def spy(args, **kw):
            calls.append(list(args))
            return real(args, **kw)

        monkeypatch.setattr(merge_commit, "run_git", spy)
        out = _call(root, params)
        assert out["ok"] is True, out
        assert len(out["run_records_resolved"]) == 2 * n
        counts.append(len(calls))
        monkeypatch.undo()
    assert counts[0] == counts[1]


@pytest.mark.parametrize("staged", [False, True])
def test_a_dirty_local_plan_takes_the_winning_origin_plan_and_keeps_its_bytes_as_a_blob(tmp_path, staged):
    root, params = _build(tmp_path, superseded_is_ours=False)
    _write(root, _plan(0), "# plan, local dirt\n")
    if staged:
        _git(["add", _plan(0)], root)

    out = _call(root, params)

    assert out["ok"] is True, out
    assert (root / _plan(0)).read_text(encoding="utf-8") == "# plan, superseded\n"
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == "# plan, superseded\n"
    assert _git(["status", "--porcelain", "--untracked-files=no"], root) == ""
    losers = [e["losing_blob"] for e in out["run_records_resolved"] if e["path"] == _plan(0)]
    assert "# plan, local dirt\n" in [_git(["cat-file", "blob", sha], root) for sha in losers]


_DOC = "title\n\none\ntwo\nthree\nfour\nfive\nsix\n"
_ORIGIN_DOC = _DOC.replace("two", "two origin")
_LOCAL_DOC = _DOC.replace("two", "two local")


def _named(tmp_path: Path, shape: str, runs: int = 1, autocrlf: bool = False):
    """Diverged branches over a multi-line plan each run's halt record names.

    ``shape``: ``ours`` / ``origin`` (both sides rewrite record and plan; that side wins) or
    ``clean`` (only origin changes the plan; no record changes).
    """
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], root)
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", str(autocrlf).lower())):
        _git(["config", key, value], root)
    for run in range(runs):
        _write(root, _halted(run), _base(run))
        _write(root, _plan(run), _DOC)
    _write(root, "src.txt", "base\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "base"], root)
    for branch in ("theirs", "main"):
        _git(["checkout", "-q", *(["-b"] if branch == "theirs" else []), branch], root)
        local = branch == "main"
        for run in range(runs):
            if shape == "clean":
                if not local:
                    _write(root, _plan(run), _ORIGIN_DOC)
                continue
            _write(root, _halted(run), _superseded(run) if local == (shape == "ours") else _done(run))
            _write(root, _plan(run), _LOCAL_DOC if local else _ORIGIN_DOC)
        _write(root, f"{branch}.txt", "x\n")
        if not local:
            _write(root, "src.txt", "origin\n")
        _git(["add", "-A"], root)
        _git(["commit", "-q", "-m", branch], root)
    return root, {
        "theirs_ref": "theirs",
        "resolved_dir": ".",
        "conflicted": [],
        "message": "Merge theirs into main",
        "expected_head": _head(root),
    }


def _text(root: Path, rel: str) -> str:
    return (root / rel).read_bytes().decode("utf-8")


def _unstaged(root: Path) -> list:
    assert _git(["diff", "--cached", "--name-only"], root) == ""
    return _git(["diff", "--name-only"], root).split()


def _blobs(root: Path, out: dict, rel: str) -> list:
    return [
        _git(["cat-file", "blob", e["losing_blob"]], root)
        for e in out.get("run_records_resolved", []) if e["path"] == rel
    ]


@pytest.mark.parametrize("edit", ["six", "two", "both"])
def test_a_dirty_plan_under_an_ours_winner_keeps_every_hand_edit_byte_for_byte(tmp_path, edit):
    root, params = _named(tmp_path, "ours")
    dirt = _LOCAL_DOC
    for word in ("six", "two"):
        if edit in (word, "both"):
            dirt = dirt.replace(word, f"{word} hand")
    _write(root, _plan(0), dirt)

    out = _call(root, params)

    assert out["ok"] is True, out
    assert _text(root, _plan(0)) == dirt
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == _LOCAL_DOC
    assert dirt not in _blobs(root, out, _plan(0))
    assert _unstaged(root) == [_plan(0)]


@pytest.mark.parametrize("shape", ["origin", "clean"])
@pytest.mark.parametrize("staged", [False, True])
def test_a_non_overlapping_hand_edit_is_kept_and_not_staged(tmp_path, shape, staged):
    root, params = _named(tmp_path, shape)
    _write(root, _plan(0), (_DOC if shape == "clean" else _LOCAL_DOC).replace("six", "six hand"))
    if staged:
        _git(["add", _plan(0)], root)

    out = _call(root, params)

    assert out["ok"] is True, out
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == _ORIGIN_DOC
    assert _text(root, _plan(0)) == _ORIGIN_DOC.replace("six", "six hand")
    assert _unstaged(root) == [_plan(0)]


@pytest.mark.parametrize("shape", ["origin", "clean"])
@pytest.mark.parametrize("both", [False, True])
def test_an_overlapping_hand_edit_takes_the_landed_text_and_is_saved_as_a_blob(tmp_path, shape, both):
    root, params = _named(tmp_path, shape)
    dirt = _DOC.replace("two", "two hand")
    if both:
        dirt = dirt.replace("six", "six hand")
    _write(root, _plan(0), dirt)

    out = _call(root, params)

    assert out["ok"] is True, out
    expected = _ORIGIN_DOC.replace("six", "six hand") if both else _ORIGIN_DOC
    assert _text(root, _plan(0)) == expected
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == _ORIGIN_DOC
    # A conflicted plan is listed a second time, for the losing committed side.
    assert dirt in _blobs(root, out, _plan(0))
    assert _unstaged(root) == ([_plan(0)] if both else [])


def test_a_dirty_record_does_not_cost_the_dirty_plan_its_clear_hand_edits(tmp_path):
    root, params = _named(tmp_path, "origin")
    _write(root, _halted(0), _record(0, "local note", "2026-12-11T00:30:00+00:00"))
    dirt = _LOCAL_DOC.replace("two", "two hand").replace("six", "six hand")
    _write(root, _plan(0), dirt)

    out = _call(root, params)

    assert out["ok"] is True, out
    assert _text(root, _plan(0)) == _ORIGIN_DOC.replace("six", "six hand")
    assert _git(["show", f"HEAD:{_plan(0)}"], root) == _ORIGIN_DOC
    assert _git(["show", f":{_plan(0)}"], root) == _ORIGIN_DOC
    assert dirt in _blobs(root, out, _plan(0))


def test_a_crlf_checkout_settles_by_line_and_keeps_its_newlines(tmp_path):
    root, params = _named(tmp_path, "clean", autocrlf=True)
    dirt = _DOC.replace("two", "two hand").replace("six", "six hand").replace("\n", "\r\n")
    _write(root, _plan(0), dirt)

    out = _call(root, params)

    assert out["ok"] is True, out
    expected = _ORIGIN_DOC.replace("six", "six hand").replace("\n", "\r\n")
    assert (root / _plan(0)).read_bytes() == expected.encode()


def test_a_lost_cas_puts_a_settled_plan_back(tmp_path, monkeypatch):
    root, params = _named(tmp_path, "clean")
    dirt = _DOC.replace("two", "two hand")
    _write(root, _plan(0), dirt)
    old, index = _head(root), _git(["ls-files", "-s"], root)
    real = merge_commit.run_git

    def lose_cas(args, **kw):
        if "update-ref" in args:
            return GitResult(returncode=1, stdout="", stderr="cannot lock ref", timed_out=False)
        return real(args, **kw)

    monkeypatch.setattr(merge_commit, "run_git", lose_cas)

    out = _call(root, params)

    assert out["refused"] == "head-moved", out
    assert _head(root) == old and _git(["ls-files", "-s"], root) == index
    assert _text(root, _plan(0)) == dirt


def test_an_unrelated_dirty_file_refuses_and_leaves_the_named_plan_untouched(tmp_path):
    root, params = _named(tmp_path, "clean")
    dirt = _DOC.replace("two", "two hand")
    _write(root, _plan(0), dirt)
    _write(root, "src.txt", "local dirt\n")

    out = _call(root, params)

    assert out["refused"] == "dirty-target", out
    assert _head(root) == params["expected_head"]
    assert _text(root, _plan(0)) == dirt and _text(root, "src.txt") == "local dirt\n"


def test_a_record_that_only_mentions_the_plan_path_does_not_name_it(tmp_path):
    root, params = _named(tmp_path, "clean")
    _write(root, _halted(0), _record(0, f"see {_plan(0)}", "2026-12-11T05:00:00+00:00").replace(
        f'"{HALT_PLAN_FIELD}": "{_plan(0)}"', f'"{HALT_PLAN_FIELD}": "docs/plans/else.md"'
    ))
    _git(["commit", "-q", "-am", "rename plan"], root)
    _write(root, _plan(0), _DOC.replace("two", "two hand"))

    out = _call(root, {**params, "expected_head": _head(root)})

    assert out["refused"] == "dirty-target", out


def test_spawn_count_is_independent_of_dirty_named_plan_count(tmp_path, monkeypatch):
    counts = []
    real = merge_commit.run_git
    for n in (1, 3):
        root, params = _named(tmp_path / f"n{n}", "clean", runs=n)
        for run in range(n):
            _write(root, _plan(run), _DOC.replace("two", f"two hand {run}"))
        calls: list = []

        def spy(args, **kw):
            calls.append(list(args))
            return real(args, **kw)

        monkeypatch.setattr(merge_commit, "run_git", spy)
        out = _call(root, params)
        assert out["ok"] is True, out
        assert len(out["run_records_resolved"]) == n
        counts.append(len(calls))
        monkeypatch.undo()
    assert counts[0] == counts[1]


def test_a_dirty_plan_the_merge_did_not_conflict_on_still_refuses(tmp_path):
    root, params = _build(tmp_path, superseded_is_ours=False)
    _git(["checkout", "-q", "theirs"], root)
    _write(root, "docs/other.md", "theirs\n")
    _git(["add", "docs/other.md"], root)
    _git(["commit", "-q", "-m", "other"], root)
    _git(["checkout", "-q", "main"], root)
    _write(root, "docs/other.md", "local untracked\n")

    out = _call(root, params)

    assert out["refused"] == "dirty-target", out
    assert _head(root) == params["expected_head"]
    assert (root / "docs/other.md").read_text(encoding="utf-8") == "local untracked\n"
