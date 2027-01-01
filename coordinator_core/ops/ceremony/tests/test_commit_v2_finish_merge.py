"""`ceremony.commit_v2` `finish_merge` lands a two-parent commit on a real mid-merge repo, refuses a
non-boolean before any write, and leaves a call without the key refused as before."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SID = "11111111-2222-4333-8444-555555555555"
_PATHS = ["auto.txt", "shared.txt"]


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=check,
        **no_console_creationflags(),
    ).stdout.strip()


def _w(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8", newline="\n")


def _call(repo: Path, params: dict) -> dict:
    return commit_v2._handler(params, repo_root=repo / ".git")


def _params(**extra) -> dict:
    return {"paths": list(_PATHS), "message": "merge other\n", "session_id": _SID, **extra}


@pytest.fixture
def merging(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in ("shared.txt", "auto.txt", "kept.txt"):
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    _w(r, "auto.txt", "other auto\n")
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    _w(r, "kept.txt", "mine kept\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    assert (r / ".git" / "MERGE_HEAD").exists()
    return r


_BIG = b"withheld orphan-run line\n" * 150_000
_WITHHELD = "state/warp/w1/withheld-blobs/9a5db7dbcc.txt"
_EVICTED = "state/warp/w1/evicted.json"


def _merge_of(tmp_path: Path, theirs: dict, mine: dict | None = None) -> Path:
    """A repo mid-merge: `shared.txt` conflicts; `theirs` files arrive from MERGE_HEAD, `mine` ones sit at HEAD."""
    r = tmp_path / "wm"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    _w(r, "shared.txt", "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")

    def put(files: dict) -> None:
        for rel, data in files.items():
            (r / rel).parent.mkdir(parents=True, exist_ok=True)
            (r / rel).write_bytes(data)

    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    put(theirs)
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    put(mine or {})
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "my side")
    _git(r, "merge", "other", check=False)
    assert (r / ".git" / "MERGE_HEAD").exists()
    _w(r, "shared.txt", "resolved\n")
    return r


@pytest.mark.parametrize("side", ["theirs", "mine"])
def test_parent_identical_oversize_withheld_blob_lands_with_the_parent_oid(tmp_path, side):
    evicted = {_EVICTED: b'{"evicted": ["' + _WITHHELD.encode() + b'"]}\n'}
    if side == "theirs":
        r = _merge_of(tmp_path, {_WITHHELD: _BIG, **evicted})
    else:
        r = _merge_of(tmp_path, {_WITHHELD: _BIG + b"their edit\n", **evicted}, {_WITHHELD: _BIG})
        (r / _WITHHELD).write_bytes(_BIG)
    parent_oid = _git(r, "rev-parse", ("MERGE_HEAD:" if side == "theirs" else "HEAD:") + _WITHHELD)

    reply = _call(r, {"paths": ["shared.txt", _WITHHELD, _EVICTED], "message": "merge other\n",
                      "session_id": _SID, "finish_merge": True})

    assert reply["committed"] is True, reply
    assert len(_parents(r)) == 2
    assert _git(r, "rev-parse", "HEAD:" + _WITHHELD) == parent_oid
    assert (r / _WITHHELD).read_bytes() == _BIG
    assert _git(r, "show", "HEAD:" + _EVICTED) == (r / _EVICTED).read_text(encoding="utf-8").strip()


def test_authored_oversize_state_blob_on_a_merge_is_still_refused(tmp_path):
    r = _merge_of(tmp_path, {_WITHHELD: _BIG})
    (r / _WITHHELD).write_bytes(_BIG + b"authored resolution\n")
    (r / "state/warp/w1/authored.txt").write_bytes(_BIG)
    before = _git(r, "rev-parse", "HEAD")

    for rel in (_WITHHELD, "state/warp/w1/authored.txt"):
        reply = _call(r, {"paths": ["shared.txt", rel], "message": "merge other\n",
                          "session_id": _SID, "finish_merge": True})
        assert reply["committed"] is False
        assert "state_blob_gate" in reply["error"] and rel in reply["error"]
    assert _git(r, "rev-parse", "HEAD") == before
    assert (r / ".git" / "MERGE_HEAD").exists()


def test_a_merge_of_several_hundred_resolved_paths_finishes(tmp_path):
    theirs = {f"state/warp/w2/items/i{n:03}.json": b'{"n": %d}\n' % n for n in range(320)}
    theirs[_WITHHELD] = _BIG
    r = _merge_of(tmp_path, theirs)
    oid = _git(r, "rev-parse", "MERGE_HEAD:" + _WITHHELD)

    reply = _call(r, {"paths": ["shared.txt", *theirs], "message": "merge other\n",
                      "session_id": _SID, "finish_merge": True})

    assert reply["committed"] is True, reply
    assert len(_parents(r)) == 2
    assert _git(r, "rev-parse", "HEAD:" + _WITHHELD) == oid


def test_oversize_state_blob_on_a_non_merge_commit_is_still_refused(tmp_path):
    r = tmp_path / "plain"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _w(r, "a.txt", "a\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    (r / _WITHHELD).parent.mkdir(parents=True)
    (r / _WITHHELD).write_bytes(_BIG)

    reply = _call(r, {"paths": [_WITHHELD], "message": "add\n", "session_id": _SID})

    assert reply["committed"] is False
    assert "state_blob_gate" in reply["error"]


def _parents(repo: Path) -> list:
    raw = _git(repo, "cat-file", "-p", "HEAD")
    return [ln.split()[1] for ln in raw.splitlines() if ln.startswith("parent ")]


def test_finish_merge_lands_two_parents_and_reports_merge_parent(merging):
    old_head = _git(merging, "rev-parse", "HEAD")
    merge_head = _git(merging, "rev-parse", "MERGE_HEAD")
    _w(merging, "shared.txt", "resolved\n")

    reply = _call(merging, _params(finish_merge=True))

    assert reply["committed"] is True, reply
    assert reply["merge_parent"] == merge_head
    assert _parents(merging) == [old_head, merge_head]
    assert _git(merging, "rev-parse", "HEAD") == reply["sha"]
    assert not (merging / ".git" / "MERGE_HEAD").exists()


def test_finish_merge_still_refuses_a_conflict_marker(merging):
    before = _git(merging, "rev-parse", "HEAD")

    reply = _call(merging, _params(finish_merge=True))

    assert reply["committed"] is False
    assert _git(merging, "rev-parse", "HEAD") == before
    assert (merging / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize("bad", ["yes", 1, None, []])
def test_non_boolean_finish_merge_is_refused_before_any_write(merging, bad):
    before = _git(merging, "rev-parse", "HEAD")
    _w(merging, "shared.txt", "resolved\n")

    reply = _call(merging, _params(finish_merge=bad))

    assert reply["committed"] is False
    assert "finish_merge must be a boolean" in reply["error"]
    assert _git(merging, "rev-parse", "HEAD") == before
    assert (merging / ".git" / "MERGE_HEAD").exists()


def test_absent_key_keeps_the_mid_merge_refusal(merging):
    before = _git(merging, "rev-parse", "HEAD")
    _w(merging, "shared.txt", "resolved\n")

    reply = _call(merging, _params())

    assert reply["committed"] is False
    assert "MERGE_HEAD" in reply["error"]
    assert _git(merging, "rev-parse", "HEAD") == before
    assert "merge_parent" not in reply


def test_ordinary_commit_carries_no_merge_parent(tmp_path):
    r = tmp_path / "plain"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _w(r, "a.txt", "a\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _w(r, "a.txt", "b\n")

    reply = _call(r, {"paths": ["a.txt"], "message": "edit\n", "session_id": _SID})

    assert reply["committed"] is True, reply
    assert "merge_parent" not in reply


_MIXED = ["state/x.yaml", "coordinator_core/y.py"]


@pytest.fixture
def mixed_merging(tmp_path):
    r = tmp_path / "m"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in _MIXED:
        (r / n).parent.mkdir(parents=True, exist_ok=True)
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "state/x.yaml", "other\n")
    _w(r, "coordinator_core/y.py", "other\n")
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "coordinator_core/y.py", "mine\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    assert (r / ".git" / "MERGE_HEAD").exists()
    return r


def _mixed_params(**extra) -> dict:
    return {"paths": list(_MIXED), "message": "merge other\n", "session_id": _SID, **extra}


def test_mixed_finish_merge_lands_one_two_parent_commit(mixed_merging):
    r = mixed_merging
    old_head = _git(r, "rev-parse", "HEAD")
    merge_head = _git(r, "rev-parse", "MERGE_HEAD")
    _w(r, "coordinator_core/y.py", "resolved\n")

    reply = _call(r, _mixed_params(finish_merge=True))

    assert reply["committed"] is True, reply
    assert _parents(r) == [old_head, merge_head]
    assert _git(r, "rev-list", "--count", f"{old_head}..HEAD") == "2"
    assert "(process files)" not in _git(r, "log", "-1", "--format=%s")


def test_mixed_retry_without_merge_head_still_splits(mixed_merging):
    r = mixed_merging
    _git(r, "merge", "--abort")
    _w(r, "state/x.yaml", "edit\n")
    _w(r, "coordinator_core/y.py", "edit\n")

    reply = _call(r, _mixed_params(finish_merge=True))

    assert reply["committed"] is True, reply
    assert len(_parents(r)) == 1
    assert "(process files)" in _git(r, "log", "-1", "--format=%s")


def test_mixed_without_finish_merge_keeps_the_mid_merge_refusal(mixed_merging):
    r = mixed_merging
    before = _git(r, "rev-parse", "HEAD")
    _w(r, "coordinator_core/y.py", "resolved\n")

    reply = _call(r, _mixed_params())

    assert reply["committed"] is False
    assert _git(r, "rev-parse", "HEAD") == before
    assert (r / ".git" / "MERGE_HEAD").exists()


def test_finish_merge_lands_undeclared_main_side_paths_from_the_resolved_index(tmp_path):
    r = tmp_path / "side"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in ("shared.txt", "theirs.txt", "gone.txt"):
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    _w(r, "theirs.txt", "other theirs\n")
    (r / "gone.txt").unlink()
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    old_head = _git(r, "rev-parse", "HEAD")
    merge_head = _git(r, "rev-parse", "MERGE_HEAD")
    _w(r, "shared.txt", "resolved\n")

    undeclared = _call(r, {"paths": ["shared.txt"], "message": "merge other\n", "session_id": _SID, "finish_merge": True})
    assert undeclared["committed"] is False
    assert "UNDECLARED STAGED DELETION" in undeclared["error"]
    assert (r / ".git" / "MERGE_HEAD").exists()

    reply = _call(r, {"paths": ["shared.txt"], "message": "merge other, removing gone.txt\n", "session_id": _SID, "finish_merge": True})

    assert reply["committed"] is True, reply
    assert _parents(r) == [old_head, merge_head]
    assert _git(r, "show", "HEAD:theirs.txt") == "other theirs"
    assert _git(r, "ls-tree", "--name-only", "HEAD", "gone.txt") == ""
    assert _git(r, "status", "--porcelain", "--untracked-files=no") == ""


def test_finish_merge_with_a_marker_in_the_declared_path_still_refuses_with_main_side_paths(tmp_path):
    """Conflict markers left in the declared path refuse even when clean main-side paths ride along."""
    r = tmp_path / "marked"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in ("shared.txt", "theirs.txt"):
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    _w(r, "theirs.txt", "other theirs\n")
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    before = _git(r, "rev-parse", "HEAD")

    reply = _call(r, {"paths": ["shared.txt"], "message": "merge other\n", "session_id": _SID, "finish_merge": True})

    assert reply["committed"] is False
    assert _git(r, "rev-parse", "HEAD") == before
    assert (r / ".git" / "MERGE_HEAD").exists()


def test_finish_merge_lands_a_gate_relevant_undeclared_side_path_as_git_resolved_it(tmp_path):
    """A merge-moved path the caller did not declare is landed as git resolved it; the pre-commit
    gates judge only the declared paths, so a hardcoded home path in a side path rides through."""
    r = tmp_path / "leak"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in ("shared.txt", "theirs.py"):
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    leak = 'ROOT = "/Users/someone/project/data"\n'
    _w(r, "theirs.py", leak)
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    _w(r, "shared.txt", "resolved\n")

    reply = _call(r, {"paths": ["shared.txt"], "message": "merge other\n", "session_id": _SID, "finish_merge": True})

    assert reply["committed"] is True, reply
    assert len(_parents(r)) == 2
    assert _git(r, "show", "HEAD:theirs.py") + "\n" == leak


def _octopus(tmp_path: Path) -> Path:
    """HEAD plus two side commits; MERGE_HEAD is written with both side shas, one per line."""
    r = tmp_path / "oct"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    _w(r, "seed.txt", "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    shas = []
    for n in ("one", "two"):
        _git(r, "checkout", "-q", "-b", n, "base")
        _w(r, n + ".txt", n + " content\n")
        _git(r, "add", ".")
        _git(r, "commit", "-q", "-m", n)
        shas.append(_git(r, "rev-parse", "HEAD"))
    _git(r, "checkout", "-q", "base")
    (r / ".git" / "MERGE_HEAD").write_text("\n".join(shas) + "\n", encoding="utf-8")
    return r


def _identical(r: Path, paths: list) -> set:
    from coordinator_core.ops.ceremony.commit_gates import merge_parent_identical_paths

    return merge_parent_identical_paths(r, paths, lambda p: (r / p).read_bytes() if (r / p).is_file() else None)


def test_octopus_later_parent_blob_is_exempt(tmp_path):
    r = _octopus(tmp_path)
    _w(r, "one.txt", "one content\n")
    _w(r, "two.txt", "two content\n")
    assert _identical(r, ["one.txt", "two.txt"]) == {"one.txt", "two.txt"}


def test_octopus_authored_blob_is_not_exempt(tmp_path):
    r = _octopus(tmp_path)
    _w(r, "one.txt", "one content\n")
    _w(r, "two.txt", "authored resolution\n")
    assert _identical(r, ["one.txt", "two.txt"]) == {"one.txt"}
