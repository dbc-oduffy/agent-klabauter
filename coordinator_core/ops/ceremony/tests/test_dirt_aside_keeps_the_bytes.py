"""A set-aside edit comes back byte for byte: through the push merge, through push.restore_dirt_aside, and from a
record written before the diff was kept as a file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import push_restore_dirt_aside as op
from coordinator_core.testing import git_setup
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
    return git_setup.run(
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
    ("diff.context", "0"),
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


def _text(top: bytes, last: bytes = b"h") -> bytes:
    return b"\n".join([top, *LINES[1:-1], last]) + b"\n"


def _two_commits(tmp_path, names):
    repo = tmp_path / "repo"
    _init(repo)
    for name in names:
        old = _commit(repo, name, _text(b"a"))
    for name in names:
        new = _commit(repo, name, _text(b"a", b"h-up"))
    _git(["checkout", "-q", old], repo)
    return repo, old, new


def test_an_edit_of_a_linked_worktree_returns_there_whoever_asks(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    linked = tmp_path / "linked"
    _git(["worktree", "add", "-q", "--detach", str(linked), old], repo)
    (linked / PLAN).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(linked, [PLAN], old)
    _git(["checkout", "-q", new], linked)
    _git(["checkout", "-q", new], repo)

    result = dirt_aside.restore(repo, record_id)

    assert result["restored"] == [PLAN] and result["conflicted"] == []
    assert Path(result["worktree"]) == linked.resolve()
    assert (linked / PLAN).read_bytes() == _text(b"a-edit", b"h-up")
    assert (repo / PLAN).read_bytes() == _text(b"a", b"h-up")


def test_an_edit_whose_worktree_is_gone_touches_no_other_and_names_the_patch(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    linked = tmp_path / "linked"
    _git(["worktree", "add", "-q", "--detach", str(linked), old], repo)
    (linked / PLAN).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(linked, [PLAN], old)
    _git(["worktree", "remove", str(linked)], repo)
    _git(["checkout", "-q", new], repo)

    with pytest.raises(ValueError, match="is gone") as refused:
        dirt_aside.restore(repo, record_id)

    held = Path(str(refused.value).split("the patch files are in ", 1)[1])
    assert b"+a-edit" in (held / "edit.patch").read_bytes()
    assert (repo / PLAN).read_bytes() == _text(b"a", b"h-up")


def test_staged_content_that_differs_from_the_file_is_staged_again(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    (repo / PLAN).write_bytes(_text(b"a-staged"))
    _git(["add", "--", PLAN], repo)
    (repo / PLAN).write_bytes(_text(b"a-later"))
    record_id = dirt_aside.set_aside(repo, [PLAN], old)
    _git(["checkout", "-q", new], repo)

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": []}

    assert (repo / PLAN).read_bytes() == _text(b"a-later", b"h-up")
    assert _git(["show", f":{PLAN}"], repo) == _text(b"a-staged", b"h-up").decode()


def test_staged_content_that_no_longer_applies_is_named_and_kept(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    (repo / PLAN).write_bytes(_text(b"a", b"h-mine"))
    _git(["add", "--", PLAN], repo)
    (repo / PLAN).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(repo, [PLAN], old)
    _git(["checkout", "-q", new], repo)

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": [], "staged_left": [PLAN]}

    assert (repo / PLAN).read_bytes() == _text(b"a-edit", b"h-up")
    assert _git(["show", f":{PLAN}"], repo) == _text(b"a", b"h-up").decode()
    assert dirt_aside.list_records(repo)[0]["staged_left"] == [PLAN]
    assert b"+h-mine" in (repo / ".git" / "coordinator" / "dirt-aside" / record_id / "staged.patch").read_bytes()


def test_one_file_edited_since_holds_back_only_itself_and_a_repeat_takes_it(tmp_path):
    names = [PLAN, "odd [1].md"]
    repo, old, new = _two_commits(tmp_path, names)
    for name in names:
        (repo / name).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(repo, names, old)
    _git(["checkout", "-q", new], repo)
    (repo / names[1]).write_bytes(b"someone else\n")

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": [names[1]]}
    assert (repo / PLAN).read_bytes() == _text(b"a-edit", b"h-up")
    assert (repo / names[1]).read_bytes() == b"someone else\n"
    assert not dirt_aside.list_records(repo)[0]["restored"]

    (repo / names[1]).write_bytes(_text(b"a", b"h-up"))
    assert dirt_aside.restore(repo, record_id) == {"restored": [names[1]], "conflicted": []}
    assert (repo / PLAN).read_bytes() == (repo / names[1]).read_bytes() == _text(b"a-edit", b"h-up")
    assert dirt_aside.list_records(repo)[0]["restored"]


def test_a_file_deleted_upstream_holds_back_only_itself(tmp_path):
    repo, old, _ = _two_commits(tmp_path, [PLAN, "gone.md"])
    for name in (PLAN, "gone.md"):
        (repo / name).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(repo, [PLAN, "gone.md"], old)
    _git(["rm", "-q", "gone.md"], repo)
    _git(["commit", "-q", "-m", "drop"], repo)

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": ["gone.md"]}
    assert (repo / PLAN).read_bytes() == _text(b"a-edit")
    assert not (repo / "gone.md").exists()


def test_a_record_that_cannot_be_written_leaves_the_edit_and_stops_the_merge(tmp_path, monkeypatch):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    (repo / PLAN).write_bytes(_text(b"a-edit"))

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(dirt_aside, "attribute", lambda _root, paths: {p: {"holders": ["x"], "dead": True} for p in paths})
    monkeypatch.setattr(dirt_aside, "_write_record", full)

    kept, record_id = push_mod._aside_dead_session_dirt(repo, old, new)

    assert record_id is None and "No space left" in kept
    assert (repo / PLAN).read_bytes() == _text(b"a-edit")


def test_a_leftover_folder_of_a_removed_worktree_is_no_worktree(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    linked = repo / "inside" / "linked"
    _git(["worktree", "add", "-q", "--detach", str(linked), old], repo)
    (linked / PLAN).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(linked, [PLAN], old)
    (linked / ".git").unlink()
    _git(["checkout", "-q", new], repo)

    with pytest.raises(ValueError, match="is gone"):
        dirt_aside.restore(repo, record_id)
    assert not dirt_aside.list_records(repo)[0]["restored"]


def test_a_file_taken_out_of_the_index_is_refused_and_stays(tmp_path):
    repo, old, _ = _two_commits(tmp_path, [PLAN])
    (repo / PLAN).write_bytes(_text(b"a-edit"))
    _git(["rm", "-q", "-f", "--cached", PLAN], repo)

    with pytest.raises(RuntimeError, match="not in the index"):
        dirt_aside.set_aside(repo, [PLAN], old)
    assert (repo / PLAN).read_bytes() == _text(b"a-edit")


def test_a_change_only_in_the_index_is_staged_again(tmp_path):
    repo, old, new = _two_commits(tmp_path, [PLAN])
    (repo / PLAN).write_bytes(_text(b"a-staged"))
    _git(["add", "--", PLAN], repo)
    (repo / PLAN).write_bytes(_text(b"a"))
    record_id = dirt_aside.set_aside(repo, [PLAN], old)
    _git(["checkout", "-q", new], repo)

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": []}
    assert (repo / PLAN).read_bytes() == _text(b"a", b"h-up")
    assert _git(["show", f":{PLAN}"], repo) == _text(b"a-staged", b"h-up").decode()


def test_a_file_staged_since_holds_back_only_itself(tmp_path):
    names = [PLAN, "b.md"]
    repo, old, new = _two_commits(tmp_path, names)
    for name in names:
        (repo / name).write_bytes(_text(b"a-edit"))
    record_id = dirt_aside.set_aside(repo, names, old)
    _git(["checkout", "-q", new], repo)
    (repo / "b.md").write_bytes(b"someone else\n")
    _git(["add", "--", "b.md"], repo)
    (repo / "b.md").write_bytes(_text(b"a", b"h-up"))  # only the index still holds it

    assert dirt_aside.restore(repo, record_id) == {"restored": [PLAN], "conflicted": ["b.md"]}
    assert _git(["show", ":b.md"], repo) == "someone else\n"
