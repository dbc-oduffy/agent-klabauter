"""`run_clearable_journal.JournalCheck` over real git repositories."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_clearable_journal
from coordinator_core.ops.dispatch_emit.run_clearable_journal import JournalCheck, JournalResult
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

RUN = "state/warp/run-1"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        **no_console_creationflags(),
    )
    return done.stdout.decode().strip()


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _commit(root: Path, files: dict) -> None:
    for rel, data in files.items():
        _write(root, rel, data)
    _git(root, "add", "-f", "--", *files)
    _git(root, "commit", "-q", "-m", "c", "--", *files)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = init_repo_from_template(tmp_path / "repo", config={"core.autocrlf": "false"})
    _commit(root, {"src/a.py": b"one\ntwo\nthree\n", ".gitignore": b"scratch/\nstate/\n"})
    return root


def _edit(path: str, old: str, new: str) -> dict:
    return {"path": path, "kind": "edit", "old": old, "new": new, "replace_all": False}


def _wrote(path: str, new: str) -> dict:
    return {"path": path, "kind": "write", "old": "", "new": new, "replace_all": False}


def _line(entry: dict) -> bytes:
    return (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")


def _journal(root: Path, *entries: dict, run: str = RUN, raw: bytes = b"") -> Path:
    _write(root, f"{run}/own-edits.jsonl", b"".join(map(_line, entries)) + raw)
    return root / run


def _read(root: Path, *entries: dict, raw: bytes = b"") -> JournalResult:
    return JournalCheck(root).read([_journal(root, *entries, raw=raw)])


HELD = JournalResult("read", ("src/a.py",))
CLEAR = JournalResult("read", ())
EDIT = _edit("src/a.py", "two\n", "TWO\n")


def test_uncommitted_edit_holds(repo):
    _write(repo, "src/a.py", b"one\nTWO\nthree\n")
    assert _read(repo, EDIT) == HELD


def test_uncommitted_write_holds(repo):
    _write(repo, "src/a.py", b"fresh\n")
    assert _read(repo, _wrote("src/a.py", "fresh\n")) == HELD


@pytest.mark.parametrize("staged", [False, True])
def test_new_file_holds(repo, staged):
    _write(repo, "src/new.py", b"x\n")
    if staged:
        _git(repo, "add", "src/new.py")
    assert _read(repo, _wrote("src/new.py", "y\n")).paths == ("src/new.py",)


def test_committed_edit_does_not_hold(repo):
    _commit(repo, {"src/a.py": b"one\nTWO\nthree\n"})
    assert _read(repo, EDIT) == CLEAR


def test_edit_no_longer_in_tree_does_not_hold(repo):
    _write(repo, "src/a.py", b"one\ntwo\nthree\nfour\n")
    assert _read(repo, EDIT) == CLEAR


def test_deleted_file_does_not_hold(repo):
    (repo / "src/a.py").unlink()
    assert _read(repo, EDIT) == CLEAR


def test_surviving_line_beside_a_peer_edit_holds(repo):
    _write(repo, "src/a.py", b"one\nalpha\npeer\ngamma\nthree\n")
    assert _read(repo, _edit("src/a.py", "two\n", "alpha\nbeta\ngamma\n")) == HELD


def test_peer_copy_of_a_common_line_does_not_hold(repo):
    landed = b"one\ndef f():\n    return None\nthree\n"
    _commit(repo, {"src/a.py": landed})
    _write(repo, "src/a.py", landed + b"def g():\n    return None\n")
    assert _read(repo, _edit("src/a.py", "two\n", "def f():\n    return None\n")) == CLEAR


def test_unreadable_head_tree_holds_without_a_git_process(repo, monkeypatch):
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    folder = _journal(repo, EDIT)
    loose = repo / ".git" / "objects" / tree[:2] / tree[2:]
    loose.chmod(0o600)
    loose.unlink()

    def no_spawn(*_args, **_kwargs):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    assert JournalCheck(repo).read([folder]) == HELD


def test_pure_removal(repo):
    removal = _edit("src/a.py", "one\ntwo\n", "one\n")
    assert _read(repo, removal) == CLEAR
    _write(repo, "src/a.py", b"one\nthree\n")
    assert _read(repo, removal) == HELD


def test_mid_line_edit_holds(repo):
    _write(repo, "src/a.py", b"one\ntwXY peer\nthree\n")
    assert _read(repo, _edit("src/a.py", "o\nth", "XY\nth")) == HELD


def test_crlf_tree_against_lf_head(repo):
    _write(repo, "src/a.py", b"one\r\ntwo\r\nthree\r\n")
    assert _read(repo, EDIT) == CLEAR
    _write(repo, "src/a.py", b"one\r\nTWO\r\nthree\r\n")
    assert _read(repo, EDIT) == HELD


@pytest.mark.parametrize("spelling", ["absolute", "extended", "src\\a.py", "SRC/A.py", "./src/../src/a.py"])
def test_path_spellings(repo, spelling):
    _write(repo, "src/a.py", b"one\nTWO\nthree\n")
    absolute = str(repo / "src" / "a.py")
    path = {"absolute": absolute, "extended": "\\\\?\\" + absolute}.get(spelling, spelling)
    assert _read(repo, {**EDIT, "path": path}) == HELD


def test_drive_letter_spelling_is_lexical():
    rel = run_clearable_journal._repo_rel
    assert rel("q:\\Made-Up\\Root\\src\\a.py", "Q:/made-up/root") == "src/a.py"
    assert rel("Q:/made-up/root2/src/a.py", "Q:/made-up/root") is None


def test_path_outside_the_repo_is_ignored(repo):
    outside = repo.parent / "outside.py"
    outside.write_bytes(b"x\n")
    assert _read(repo, _wrote(str(outside), "x\n"), _wrote("../outside.py", "x\n")) == CLEAR


@pytest.mark.parametrize("rel", ["scratch/warp/r/out.json", f"{RUN}/result.md"])
def test_ignored_output_holds_until_deleted(repo, rel):
    _write(repo, rel, b"x\n")
    assert _read(repo, _wrote(rel, "x\n")).paths == (rel,)
    (repo / rel).unlink()
    assert _read(repo, _wrote(rel, "x\n")) == CLEAR


@pytest.mark.parametrize("top", [".coordinator-local", ".Coordinator-Local"])
def test_engine_reports_do_not_hold(repo, top):
    _write(repo, f"{top}/r.md", b"x\n")
    assert _read(repo, _wrote(f"{top}/r.md", "x\n")) == CLEAR


@pytest.mark.parametrize(
    "bad",
    [b"{not json\n", b"\xff\xfe\n", b'{"path": "", "kind": "write", "old": "", "new": ""}\n', b"[1]\n"],
)
def test_bad_line_among_good_ones(repo, bad):
    _write(repo, "src/a.py", b"one\nTWO\nthree\n")
    assert _read(repo, EDIT, raw=bad) == JournalResult("bad", ("src/a.py",))


def test_line_separator_inside_a_good_line_is_not_bad(repo):
    _write(repo, "src/a.py", "one\nT\u2028W\u0085O\nthree\n".encode("utf-8"))
    assert _read(repo, _edit("src/a.py", "two\n", "T\u2028W\u0085O\n")) == HELD


def test_directory_in_the_journals_place_is_bad(repo):
    (repo / RUN / "own-edits.jsonl").mkdir(parents=True)
    assert JournalCheck(repo).read([repo / RUN]) == JournalResult("bad", ())


def test_empty_and_missing_journal_are_absent(repo):
    absent = JournalResult("absent", ())
    assert JournalCheck(repo).read([repo / RUN]) == absent
    assert _read(repo) == absent


def test_bad_wins_over_read_and_read_over_absent(repo):
    good = _journal(repo, EDIT)
    broken = _journal(repo, run="scratch/warp/run-1", raw=b"nope\n")
    missing = repo / "state/warp/run-2"
    assert JournalCheck(repo).read([good, broken]).state == "bad"
    assert JournalCheck(repo).read([missing, good]).state == "read"


def test_one_head_directory_is_parsed_once_across_runs(repo, monkeypatch):
    src_tree = _git(repo, "rev-parse", "HEAD:src")
    _write(repo, "src/a.py", b"one\nTWO\nthree\n")
    folders = [_journal(repo, EDIT, run=f"state/warp/run-{n}") for n in range(50)]
    real = run_clearable_journal.read_tree_spine
    parsed = []

    def spy(root, paths, *, root_tree_sha=None):
        parsed.append(root_tree_sha)
        return real(root, paths, root_tree_sha=root_tree_sha)

    monkeypatch.setattr(run_clearable_journal, "read_tree_spine", spy)
    check = JournalCheck(repo)
    assert all(check.read([folder]) == HELD for folder in folders)
    assert parsed.count(src_tree) == 1
    assert parsed.count(None) == 1
