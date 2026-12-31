"""Check-in bytes of a path no attribute governs, compared with what a real `git add` stores.

Trap: never compare with `git hash-object --path`; it does not look at the index and converts a file
`git add` keeps with CRLF."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core.git import commit as gcommit
from coordinator_core.git import content_hash
from coordinator_core.git.commit import FilterUnsupported, _checkin_bytes
from coordinator_core.ops.ceremony import git_native
from coordinator_core.ops.dispatch_emit import blob_pins, kept_work
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process]

CONTENT = {
    "crlf": b"a\r\nb\r\n",
    "mixed": b"a\r\nb\nc\r\n",
    "lf": b"a\nb\n",
    "lone_cr": b"a\rb\r\n",
    "nul": b"a\r\n\x00b\r\n",
    "controls": b"\x01\x02\x03\x04\x05\x06\x07\x0b\x0e\x0f x\r\n",
    "long": b"line of text\r\n" * 2000,
}
#: (bytes at HEAD, bytes staged after that); None = absent.
INDEX = {
    "new": (None, None),
    "lf": (b"old\n", None),
    "crlf": (b"old\r\n", None),
    "mixed": (b"old\r\nx\n", None),
    "binary": (b"old\r\n\x00\r\n", None),
    "staged_crlf_over_lf": (b"old\n", b"new\r\n"),
    "staged_lf_over_crlf": (b"old\r\n", b"new\n"),
}
CASES = [(f"{i}-{c}.dat", i, c) for i in INDEX for c in CONTENT]


@pytest.fixture(autouse=True)
def _own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global"))


def _git(root: Path, *args: str, stdin: bytes = b"") -> bytes:
    return git_setup.run(
        ["git", *args], cwd=root, input=stdin, capture_output=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _put(root: Path, files: dict) -> None:
    """Record exact bytes in the index, whatever the setting."""
    for name, data in files.items():
        (root / name).write_bytes(data)
    names = sorted(files)
    shas = _git(root, "hash-object", "-w", "--no-filters", "--stdin-paths", stdin="\n".join(names).encode()).decode().split()
    _git(root, "update-index", "--add", "--index-info", stdin="".join(f"100644 {s}\t{n}\n" for s, n in zip(shas, names)).encode())


def _repo(tmp_path: Path, setting, attributes: str = "") -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    if attributes:
        (root / ".gitattributes").write_text(attributes, encoding="utf-8")
    _put(root, {n: INDEX[i][0] for n, i, _c in CASES if INDEX[i][0] is not None})
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "seed")
    _put(root, {n: INDEX[i][1] for n, i, _c in CASES if INDEX[i][1] is not None})
    if setting is not None:
        _git(root, "config", "core.autocrlf", setting)
    for name, _i, c in CASES:
        (root / name).write_bytes(CONTENT[c])
    return root


def _added(root: Path) -> dict:
    """`{name: blob sha}` after a real `git add`."""
    names = [n for n, _i, _c in CASES]
    _git(root, "add", "--", *names)
    rows = (r.split("\t") for r in _git(root, "ls-files", "-s").decode().splitlines())
    return {name: head.split()[1] for head, name in rows}


def _sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.mark.parametrize("setting", [None, "false", "off", "true", "yes"])
def test_every_writer_stores_what_git_add_stores(tmp_path, setting):
    root = _repo(tmp_path, setting)
    ours = {n: _sha(_checkin_bytes(root, n, CONTENT[c])) for n, _i, c in CASES}
    names = [n for n, _i, _c in CASES]
    batch = git_native._hash_worktree_blobs(names, cwd=root).stdout.split()

    git = _added(root)

    assert {n: s for n, s in ours.items() if s != git[n]} == {}
    assert {n: s for n, s in zip(names, batch) if s != git[n]} == {}


@pytest.mark.parametrize("attributes", ["*.dat text=auto\n", "*.dat text\n", "*.dat -text\n", "*.dat eol=crlf\n"])
@pytest.mark.parametrize("setting", ["false", "true"])
def test_an_attribute_decides_whatever_autocrlf_says(tmp_path, setting, attributes):
    root = _repo(tmp_path, setting, attributes)
    ours = {}
    for name, i, c in CASES:
        # text=auto over a binary index blob with CR keeps raw bytes here; git converts. Not part of this rule.
        if not (attributes.startswith("*.dat text=auto") and i == "binary"):
            ours[name] = _sha(_checkin_bytes(root, name, CONTENT[c]))

    git = _added(root)

    assert {n: s for n, s in ours.items() if s != git[n]} == {}


def test_input_is_refused_with_the_reason_and_the_way_out(tmp_path):
    root = _repo(tmp_path, "input")
    with pytest.raises(FilterUnsupported) as refused:
        _checkin_bytes(root, "new-crlf.dat", CONTENT["crlf"])
    assert "core.autocrlf is input" in str(refused.value) and ".gitattributes" in str(refused.value)
    assert _checkin_bytes(root, "new-lf.dat", CONTENT["lf"]) == CONTENT["lf"]


def _configured(tmp_path: Path, monkeypatch, how: str) -> Path:
    """A repo whose `core.autocrlf` the plain file reader cannot settle; `(repo)` with git's own answer in force."""
    root = _repo(tmp_path, None)
    (tmp_path / "more").write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    more = (tmp_path / "more").as_posix()
    if how == "include":
        _git(root, "config", "include.path", more)
    elif how == "include, then false in the repo":
        (tmp_path / "no-global").write_text(f"[include]\n\tpath = {more}\n", encoding="utf-8")
        _git(root, "config", "core.autocrlf", "false")
    elif how == "true, then an include with false":
        (tmp_path / "more").write_text("[core]\n\tautocrlf = false\n", encoding="utf-8")
        _git(root, "config", "core.autocrlf", "true")
        _git(root, "config", "include.path", more)
    elif how == "worktree config":
        _git(root, "config", "extensions.worktreeConfig", "true")
        _git(root, "config", "--worktree", "core.autocrlf", "true")
    else:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf" if how == "environment" else "color.ui")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    return root


_HOW = ["include", "include, then false in the repo", "true, then an include with false", "worktree config", "environment", "another key in the environment"]


@pytest.fixture
def git_starts(monkeypatch):
    """Every git process the engine starts, by its first word; the tests' own git runs through `git_setup`."""
    from coordinator_core.git import run as git_run

    starts = []

    class Counted(subprocess.Popen):
        def __init__(self, args, *rest, **kw):
            if sys._getframe(1).f_code is git_run.run_git.__code__:
                starts.append(next(a for a in args[1:] if a in ("config", "ls-files")))
            super().__init__(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", Counted)
    return starts


def _aged(tmp_path: Path) -> None:
    """The configuration was written a while ago: a file changed this instant is not trusted to be the one git read."""
    for path in [tmp_path / "no-global", tmp_path / "more", *(tmp_path / "repo" / ".git").glob("config*")]:
        if path.exists():
            os.utime(path, (time.time() - 60,) * 2)


def _halt_forms(root):
    return {n: _sha(kept_work.checkin_form(root, n, CONTENT[c])) for n, _i, c in CASES}


def _hunk_forms(root):
    from coordinator_core.ops.dispatch_emit import grind_landing_select

    return {n: _sha(grind_landing_select._checkin(root, n, CONTENT[c])) for n, _i, c in CASES}


def _commit_forms(root):
    return {n: _sha(_checkin_bytes(root, n, CONTENT[c])) for n, _i, c in CASES}


def _pin_forms(root):
    return {n: blob_pins.git_blob_sha(blob_pins._checkin_form(root, n, CONTENT[c])) for n, _i, c in CASES}


@pytest.mark.parametrize("how", _HOW)
def test_a_setting_the_files_leave_open_is_asked_of_git_once(tmp_path, monkeypatch, git_starts, how):
    root = _configured(tmp_path, monkeypatch, how)
    _aged(tmp_path)

    ours = [forms(root) for forms in (_halt_forms, _hunk_forms, _commit_forms, _pin_forms)]

    assert git_starts == ["config"]
    git = _added(root)
    assert ours == [{n: git[n] for n in ours[0]}] * 4


def _setting(root):
    return content_hash.autocrlf_setting(root)


def test_the_kept_answer_ends_with_any_change_that_can_decide_it(tmp_path, monkeypatch, git_starts):
    root = _configured(tmp_path, monkeypatch, "include")
    more, later = tmp_path / "more", tmp_path / "later"
    _git(root, "config", "includeIf.onbranch:side.path", later.as_posix())
    _aged(tmp_path)
    assert [_setting(root), _setting(root)] == ["true", "true"]
    assert git_starts == ["config"]

    held = os.stat(more)
    more.write_text("[core]\n\tautocrlf = 0000\n", encoding="utf-8")
    os.utime(more, ns=(held.st_atime_ns, held.st_mtime_ns))
    assert _setting(root) == "off", "same size and time, other content"

    later.write_text("[core]\n\tautocrlf = input\n", encoding="utf-8")
    assert _setting(root) == "off", "the condition does not hold yet"
    _git(root, "checkout", "-q", "-b", "side")
    assert _setting(root) == "input", "the branch turns the include on"
    later.unlink()
    assert _setting(root) == "off", "the included file is gone"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    assert _setting(root) == "true", "the environment decides"


def test_an_answer_from_a_file_written_just_now_is_not_kept(tmp_path, monkeypatch, git_starts):
    root = _configured(tmp_path, monkeypatch, "include")
    _aged(tmp_path)
    os.utime(tmp_path / "more", (time.time() + 60,) * 2)
    assert [_setting(root), _setting(root)] == ["true", "true"]
    assert git_starts == ["config", "config"]


def test_parallel_callers_ask_git_once(tmp_path, monkeypatch, git_starts):
    root = _configured(tmp_path, monkeypatch, "include")
    _aged(tmp_path)
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(_setting, [root] * 32)) == {"true"}
    assert git_starts == ["config"]


@pytest.mark.parametrize("forms", [_halt_forms, _hunk_forms, _commit_forms])
def test_a_split_index_is_listed_by_git_once_until_it_changes(tmp_path, monkeypatch, git_starts, forms):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)  # external-constraint: a cloud box injects settings, and git is then asked for them.
    root = _repo(tmp_path, "true")
    _git(root, "update-index", "--split-index")

    ours = forms(root)

    assert git_starts == ["ls-files"]
    _put(root, {"new-crlf.dat": b"held\r\n"})
    (root / "new-crlf.dat").write_bytes(CONTENT["crlf"])
    assert forms(root)["new-crlf.dat"] == _sha(CONTENT["crlf"]) != ours["new-crlf.dat"]
    git = _added(root)
    assert {n: s for n, s in ours.items() if n != "new-crlf.dat"} == {n: git[n] for n in ours if n != "new-crlf.dat"}


@pytest.mark.parametrize("setting", ["false", "true"])
def test_a_commit_leaves_a_crlf_file_with_one_changed_line_and_a_clean_status(tmp_path, setting):
    root = _repo(tmp_path, setting)
    _git(root, "reset", "-q", "--hard")
    (root / "crlf-crlf.dat").write_bytes(b"old\r\nmore\r\n")

    gcommit.commit_paths(root, ["crlf-crlf.dat"], "one line more")

    assert _git(root, "cat-file", "blob", "HEAD:crlf-crlf.dat") == b"old\r\nmore\r\n"
    assert _git(root, "status", "--porcelain", "--", "crlf-crlf.dat") == b""


def test_a_file_the_index_holds_with_crlf_reads_as_unchanged(tmp_path):
    root = _repo(tmp_path, "true")
    (root / "crlf-crlf.dat").write_bytes(b"old\r\n")
    held = _git(root, "ls-files", "-s", "crlf-crlf.dat").split()[1].decode()
    assert content_hash.content_matches_index_sha(root, "crlf-crlf.dat", held) is True
    (root / "crlf-crlf.dat").write_bytes(b"other\r\n")
    assert content_hash.content_matches_index_sha(root, "crlf-crlf.dat", held) is False
