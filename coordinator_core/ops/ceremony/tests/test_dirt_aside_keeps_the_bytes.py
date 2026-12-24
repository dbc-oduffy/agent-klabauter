"""A set-aside edit comes back byte for byte: through the push merge, through push.restore_dirt_aside, and from a
record written before the diff was kept as a file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import push_restore_dirt_aside as op
from coordinator_core.ops.ceremony import dirt_aside, git_native
from coordinator_core.ops.ceremony import push as push_mod

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

BRANCH = "work/vm/2026-12-24"
PLAN = "plan.md"
LINES = [b"a", b"b", b"c", b"d", b"e", b"f", b"g", b"h"]


def _shape(name: str):
    """(base, edited, upstream, edited and upstream): the edit changes the first line, upstream the last."""
    ends = [b"\n"] * 8
    first, edit = b"a", b"a-edit"
    if name == "crlf":
        ends = [b"\r\n"] * 8
    elif name == "mixed":
        ends = [b"\r\n", b"\n"] * 4
    elif name == "no-final-newline":
        ends[-1] = b""
    elif name == "non-ascii":
        first, edit = "zażółć".encode(), "Ďábel – 日本 \u201cq\u201d ".encode()
    elif name == "not-utf-8":
        first, edit = b"caf\xe9", b"\x81\x8d\xff caf\xe9"

    def text(top, last):
        return b"".join(line + end for line, end in zip([top, *LINES[1:-1], last], ends))

    return text(first, b"h"), text(edit, b"h"), text(first, b"h-up"), text(edit, b"h-up")


SHAPES = ["lf", "crlf", "mixed", "no-final-newline", "non-ascii", "not-utf-8"]


def _git(args, cwd) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _init(repo: Path) -> None:
    repo.mkdir()
    _git(["init", "-q"], repo)
    for key, value in (("user.email", "t@t.example"), ("user.name", "t"), ("core.autocrlf", "false")):
        _git(["config", key, value], repo)
    _git(["checkout", "-q", "-b", BRANCH], repo)


def _commit(repo: Path, name: str, data: bytes) -> str:
    (repo / name).write_bytes(data)
    _git(["add", "--", name], repo)
    _git(["commit", "-q", "-m", name], repo)
    return _git(["rev-parse", "HEAD"], repo).strip()


def _aside(tmp_path, shape):
    """A repo at the upstream commit with the edit of the older commit set aside."""
    base, edited, upstream, both = _shape(shape)
    repo = tmp_path / "repo"
    _init(repo)
    old = _commit(repo, PLAN, base)
    new = _commit(repo, PLAN, upstream)
    _git(["checkout", "-q", old], repo)
    (repo / PLAN).write_bytes(edited)
    record_id = dirt_aside.set_aside(repo, [PLAN], old, {PLAN: ["dead"]})
    assert (repo / PLAN).read_bytes() == base
    _git(["checkout", "-q", new], repo)
    return repo, record_id, both


def _as_old_record(repo: Path, record_id: str) -> Path:
    """The record as the engine wrote it before: no patch file, the diff read as text."""
    record_dir = repo / ".git" / "coordinator" / "dirt-aside" / record_id
    record = json.loads((record_dir / "record.json").read_text(encoding="utf-8"))
    record["diff"] = record["diff"].encode("utf-8", "surrogateescape").decode("cp1252", "replace").replace("\r\n", "\n")
    (record_dir / "record.json").write_text(json.dumps(record), encoding="utf-8")
    (record_dir / "edit.patch").unlink()
    return record_dir


@pytest.mark.parametrize("shape", SHAPES)
def test_the_push_merge_puts_the_edit_back(tmp_path, monkeypatch, shape):
    base, edited, upstream, both = _shape(shape)
    origin, repo, other = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "other"
    _git(["init", "-q", "--bare", str(origin)], tmp_path)
    _init(repo)
    _commit(repo, PLAN, base)
    _git(["remote", "add", "origin", str(origin)], repo)
    _git(["push", "-q", "-u", "origin", BRANCH], repo)
    _init(other)
    _git(["remote", "add", "origin", str(origin)], other)
    _git(["fetch", "-q", "origin"], other)
    _git(["reset", "-q", "--hard", f"origin/{BRANCH}"], other)
    _commit(other, PLAN, upstream)
    _git(["push", "-q", "origin", f"HEAD:{BRANCH}"], other)
    _commit(repo, "ours.txt", b"ours\n")
    _git(["fetch", "-q", "origin"], repo)
    (repo / PLAN).write_bytes(edited)
    monkeypatch.setattr(
        dirt_aside, "attribute", lambda root, paths: {p: {"holders": ["dead"], "dead": True} for p in paths}
    )

    outcome = push_mod.push_with_retry(repo)

    assert outcome.exit_code == 0, (outcome.failed, outcome.unconfirmed)
    assert (repo / PLAN).read_bytes() == both
    assert [r["restored"] for r in dirt_aside.list_records(repo)] == [True]


@pytest.mark.parametrize("shape", SHAPES)
def test_the_named_command_puts_the_edit_back(tmp_path, shape):
    repo, record_id, both = _aside(tmp_path, shape)

    assert op.push_restore_dirt_aside({"record": record_id}, repo) == {"restored": [PLAN], "conflicted": []}

    assert (repo / PLAN).read_bytes() == both


@pytest.mark.parametrize("shape", SHAPES)
def test_an_old_record_is_restored_from_its_blob(tmp_path, shape):
    repo, record_id, both = _aside(tmp_path, shape)
    record_dir = _as_old_record(repo, record_id)

    assert op.push_restore_dirt_aside({"record": record_id}, repo) == {"restored": [PLAN], "conflicted": []}

    assert (repo / PLAN).read_bytes() == both
    assert sorted(p.name for p in record_dir.iterdir()) == ["edit.patch", "record.json"]


def test_an_old_record_whose_blob_is_gone_is_restored_from_its_text(tmp_path, monkeypatch):
    repo, record_id, both = _aside(tmp_path, "lf")
    _as_old_record(repo, record_id)
    monkeypatch.setattr(dirt_aside, "_rebuild_patch", lambda *_a: False)

    assert op.push_restore_dirt_aside({"record": record_id}, repo) == {"restored": [PLAN], "conflicted": []}

    assert (repo / PLAN).read_bytes() == both


def test_an_old_text_copy_beyond_ascii_is_refused_and_the_blob_asked_again(tmp_path, monkeypatch):
    repo, record_id, both = _aside(tmp_path, "non-ascii")
    _as_old_record(repo, record_id)
    with monkeypatch.context() as gone:
        gone.setattr(dirt_aside, "_rebuild_patch", lambda *_a: False)
        assert dirt_aside.restore(repo, record_id) == {"restored": [], "conflicted": [PLAN]}

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": []}

    assert (repo / PLAN).read_bytes() == both


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("key, value", [
    ("diff.noprefix", "true"), ("color.diff", "always"), ("diff.external", "no-such-diff-tool"),
])
def test_the_users_diff_settings_do_not_change_the_patch(tmp_path, key, value, old):
    repo = tmp_path / "repo"
    _init(repo)
    (repo / "sub").mkdir()
    _commit(repo, PLAN, b"a\nb\n")
    head = _commit(repo, "sub/" + PLAN, b"a\nb\n")
    _git(["config", key, value], repo)
    (repo / "sub" / PLAN).write_bytes(b"a-edit\nb\n")
    record_id = dirt_aside.set_aside(repo, ["sub/" + PLAN], head)
    if old:
        _as_old_record(repo, record_id)

    assert dirt_aside.restore(repo, record_id) == {"restored": ["sub/" + PLAN], "conflicted": []}

    assert (repo / "sub" / PLAN).read_bytes() == b"a-edit\nb\n"
    assert (repo / PLAN).read_bytes() == b"a\nb\n"


@pytest.mark.parametrize("old", [False, True])
def test_a_deleted_file_is_deleted_again(tmp_path, old):
    repo = tmp_path / "repo"
    _init(repo)
    head = _commit(repo, PLAN, b"a\n")
    (repo / PLAN).unlink()
    record_id = dirt_aside.set_aside(repo, [PLAN], head)
    assert (repo / PLAN).is_file()
    if old:
        _as_old_record(repo, record_id)

    assert dirt_aside.restore(repo, record_id)["restored"] == [PLAN]

    assert not (repo / PLAN).exists()


def test_a_file_edited_since_is_left_alone_and_named(tmp_path):
    repo, record_id, both = _aside(tmp_path, "lf")
    (repo / PLAN).write_bytes(b"somebody else's work\n")

    assert op.push_restore_dirt_aside({"record": record_id}, repo) == {"restored": [], "conflicted": [PLAN]}

    assert (repo / PLAN).read_bytes() == b"somebody else's work\n"
    assert [r["restored"] for r in dirt_aside.list_records(repo)] == [False]


def test_a_refused_patch_touches_nothing_and_keeps_the_record(tmp_path, monkeypatch):
    repo, record_id, both = _aside(tmp_path, "lf")
    before, real = (repo / PLAN).read_bytes(), git_native._git

    def refusing(args, **kw):
        if args[0] == "apply":
            return git_native.GitResult(1, "", "error: patch failed")
        assert args[0] != "restore", args
        return real(args, **kw)

    monkeypatch.setattr(git_native, "_git", refusing)

    assert op.push_restore_dirt_aside({"record": record_id}, repo) == {"restored": [], "conflicted": [PLAN]}
    note = push_mod._restore_dirt_aside_after_merge(repo, record_id, BRANCH)

    assert record_id in note and PLAN in note and "push.restore_dirt_aside" in note
    assert (repo / PLAN).read_bytes() == before
    assert [r["restored"] for r in dirt_aside.list_records(repo)] == [False]
