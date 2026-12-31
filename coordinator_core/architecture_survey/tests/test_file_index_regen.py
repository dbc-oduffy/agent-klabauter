"""Pins file_index_regen.main on real git fixtures: rewrite, check mode, delta record, refusals."""
from __future__ import annotations

import builtins
import io
import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from coordinator_core.architecture_survey import file_index_regen as regen
from coordinator_core.testing import git_setup
from coordinator_core.architecture_survey import mechanical_report as mr
from coordinator_core.git import run as git_run

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

INDEX = "docs/architecture/file-index.md"
CLI_PAGE = "docs/architecture/systems/operator-cli.md"
OPS_PAGE = "docs/architecture/systems/ops-flat.md"
BARE_PAGE = "docs/architecture/systems/emit-engine.md"

SOURCES = {
    "coordinator/bin/a.py": "1\n2\n",
    "coordinator/bin/lib/b.py": "x\n",
    "bin/c.py": "unterminated",
    "coordinator_core/ops/flat.py": "1\n2\n3\n",
    "coordinator_core/ops/memo/m.py": "1\n",
    "coordinator_core/ops/emit/e.py": "1\n",
    "coordinator_core/ops/emit/sections/s.py": "1\n2\n",
    "coordinator_core/alpha/a.js": "1\n2\n",
    "coordinator_core/beta/b.py": "1\n",
    "coordinator_core/alpha/tests/test_a.py": "not counted\n",
    "state/s.py": "not a system\n",
    "tools/u.py": "1\n2\n3\n",
}

TEMPLATE = """---
last_mapped: 2026-01-01
---

# File Index

**0 non-test source files across 0 systems, 0 of them paged** (0 lines), as of 2026-01-01, by 7 rules.

**0 files are unmapped** as of this run.

## Directory → system

### operator-cli — 0 files, 0 lines (2026-01-01; 3 / 9 at first mapping)

| Directory | Files | Contents |
|---|---|---|
| `coordinator/bin/` | 0 | 12 tools |
| `coordinator/bin/lib/` | *(in above)* | 1 module |
| `bin/` | 0 | own tree |

### The op layer

| Directory | Files | Lines | System |
|---|---|---|---|
| `coordinator_core/ops/*.py` (flat) | 0 | 0 | ops-flat *(was 287)* |
| `coordinator_core/ops/emit/` + `emit/sections/` | 0 | 0 | emit-engine |
| **ops-flat total** | **0** | **0** | *(was 298)* |

### support-libraries — 0 files, 0 lines (2026-01-01)

| Directory | Files |
|---|---|
| `coordinator_core/alpha/` | 0 |

### The remaining systems

| System | Directories | Files | Lines |
|---|---|---|---|
| beta-sys | `coordinator_core/beta/` | 0 | 0 |

## Tail

Hand-written note: 41 files.
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-c", "core.hooksPath=", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))


def _commit(root: Path) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c", "--allow-empty")
    return _git(root, "rev-parse", "HEAD")


def _page(system: str, extra: str) -> str:
    return f"---\nsystem: {system}\n{extra}last_mapped: 2026-01-01\n---\n\n# {system}\n\nfiles: 99 in prose\n"


def _fixture(root: Path, eol: str = "\n") -> Path:
    root.mkdir(exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for rel, text in SOURCES.items():
        _write(root, rel, text)
    _write(root, INDEX, TEMPLATE.replace("\n", eol))
    _write(root, CLI_PAGE, _page("operator-cli", "files: 0\nlines: 0\n").replace("\n", eol))
    _write(root, OPS_PAGE, _page("ops-flat", "files: 0\n").replace("\n", eol))
    _write(root, BARE_PAGE, _page("emit-engine", "").replace("\n", eol))
    _commit(root)
    return root


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A seeded, committed atlas; the working directory is its root."""
    root = _fixture(tmp_path / "repo")
    monkeypatch.chdir(root)
    assert regen.main(["--rebaseline"]) == 0
    _commit(root)
    return root


def _atlas_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted((root / "docs").rglob("*.md"))}


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    data = (root / rel).read_bytes()
    assert old.encode() in data, old
    (root / rel).write_bytes(data.replace(old.encode(), new.encode(), 1))


def test_default_rewrites_every_counted_place_and_nothing_else(repo):
    seeded = (repo / INDEX).read_text(encoding="utf-8")
    _write(repo, "coordinator/bin/lib/new.py", "1\n2\n3\n4\n")
    _write(repo, "coordinator_core/ops/flat.py", "1\n")
    sha = _commit(repo)
    assert regen.main([]) == 0

    today = date.today().isoformat()
    expected = seeded.split("<!-- generated:structure begin -->")[0]
    for old, new in (
        ("**9 non-test source files across 5 systems, 2 of them paged** (14 lines)",
         "**10 non-test source files across 5 systems, 2 of them paged** (16 lines)"),
        ("operator-cli — 3 files, 4 lines", "operator-cli — 4 files, 8 lines"),
        ("| `coordinator/bin/` | 2 |", "| `coordinator/bin/` | 3 |"),
        ("(flat) | 1 | 3 |", "(flat) | 1 | 1 |"),
        ("**ops-flat total** | **2** | **4** |", "**ops-flat total** | **2** | **2** |"),
    ):
        assert old in expected, old
        expected = expected.replace(old, new)
    text = (repo / INDEX).read_text(encoding="utf-8")
    head, block = text.split("<!-- generated:structure begin -->")
    assert head == expected.replace("2026-01-01", today)
    assert f"tracked files at commit {sha[:12]};" in block
    assert "Recorded: 10 mapped files, 1 unmapped, 19 lines." in block
    assert "coordinator/bin/lib/new.py -> operator-cli 4\n" in block
    assert "unmapped: tools/u.py 3\n" in block
    assert "state/s.py" not in block and "test_a.py" not in block


def test_seeded_tables_hold_the_head_counts(repo):
    text = (repo / INDEX).read_text(encoding="utf-8")
    for row in (
        "**1 files are unmapped**",
        "| `coordinator/bin/` | 2 | 12 tools |",
        "| `coordinator/bin/lib/` | *(in above)* | 1 module |",
        "| `bin/` | 1 | own tree |",
        "| `coordinator_core/ops/emit/` + `emit/sections/` | 2 | 3 | emit-engine |",
        "support-libraries — 1 files, 2 lines",
        "| `coordinator_core/alpha/` | 1 |",
        "| beta-sys | `coordinator_core/beta/` | 1 | 1 |",
        "3 / 9 at first mapping",
        "Hand-written note: 41 files.",
    ):
        assert row in text, row


def test_check_is_current_after_a_regenerate_and_after_committing_it(repo):
    assert regen.main(["--check"]) == 0
    _write(repo, "bin/c.py", "1\n2\n")
    _commit(repo)
    assert regen.main(["--check"]) == 1
    assert regen.main([]) == 0
    assert regen.main(["--check"]) == 0
    _commit(repo)
    assert regen.main(["--check"]) == 0


@pytest.mark.parametrize(
    ("rel", "old", "new", "code"),
    [
        (INDEX, "| `coordinator/bin/` | 2 |", "| `coordinator/bin/` | 7 |", 1),
        (INDEX, "(flat) | 1 | 3 |", "(flat) | 1 | 8 |", 1),
        (INDEX, "operator-cli — 3 files", "operator-cli — 6 files", 1),
        (INDEX, "**9 non-test", "**8 non-test", 1),
        (INDEX, "bin/c.py -> operator-cli 1", "bin/c.py -> ops-flat 1", 1),
        (CLI_PAGE, "lines: 4", "lines: 5", 1),
        (INDEX, "bin/c.py -> operator-cli 1", "bin/c.py -> operator-cli 2", 2),
        (INDEX, "bin/c.py -> operator-cli 1\n", "", 2),
    ],
)
def test_check_refuses_each_wrong_count_and_writes_nothing(repo, capsys, rel, old, new, code):
    _edit(repo, rel, old, new)
    before = _atlas_bytes(repo)
    assert regen.main(["--check"]) == code
    assert _atlas_bytes(repo) == before
    out = capsys.readouterr()
    assert (f"out of date: {rel}" in out.out) if code == 1 else ("--rebaseline" in out.err)


def test_unmapped_file_is_named_in_both_modes(repo, capsys):
    for argv in (["--check"], []):
        capsys.readouterr()
        assert regen.main(argv) == 0
        assert "unmapped: tools/u.py" in capsys.readouterr().out


def test_staged_and_working_copy_changes_are_counted_as_head_has_them(repo):
    before = _atlas_bytes(repo)
    _write(repo, "coordinator/bin/staged.py", "1\n")
    _git(repo, "add", "coordinator/bin/staged.py")
    _write(repo, "coordinator/bin/untracked.py", "1\n")
    _write(repo, "coordinator/bin/a.py", "1\n2\n3\n4\n5\n")
    _git(repo, "add", "coordinator/bin/a.py")
    _write(repo, "coordinator_core/ops/flat.py", "")
    (repo / "bin/c.py").unlink()
    assert regen.main(["--check"]) == 0
    assert regen.main([]) == 0
    assert _atlas_bytes(repo) == before


@pytest.mark.parametrize("break_it", ["git", "no-atlas", "not-a-checkout", "changed-during-run"])
def test_a_run_that_cannot_finish_exits_2_and_changes_nothing(repo, monkeypatch, tmp_path, break_it):
    _write(repo, "coordinator/bin/new.py", "1\n")
    _commit(repo)
    if break_it == "git":
        real = git_run.run_git

        def failing(args, **kwargs):
            return real(["no-such-command"] if "diff-tree" in args else args, **kwargs)

        monkeypatch.setattr(git_run, "run_git", failing)
    elif break_it == "no-atlas":
        (repo / INDEX).unlink()
    elif break_it == "not-a-checkout":
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        (tmp_path / "plain").mkdir()
        monkeypatch.chdir(tmp_path / "plain")
    else:
        rewrite, raced = regen.rewrite_index, (repo / CLI_PAGE).read_bytes() + b"peer\n"

        def racing(*args):
            (repo / CLI_PAGE).write_bytes(raced)
            return rewrite(*args)

        monkeypatch.setattr(regen, "rewrite_index", racing)
    before = _atlas_bytes(repo)
    assert regen.main([]) == 2
    after = _atlas_bytes(repo)
    if break_it == "changed-during-run":
        assert after.pop(CLI_PAGE) == before.pop(CLI_PAGE) + b"peer\n"
    assert after == before


def test_pages_take_their_system_totals_and_keep_all_other_text(repo):
    assert (repo / CLI_PAGE).read_text(encoding="utf-8") == _page("operator-cli", "files: 3\nlines: 4\n")
    assert (repo / OPS_PAGE).read_text(encoding="utf-8") == _page("ops-flat", "files: 2\n")
    assert (repo / BARE_PAGE).read_text(encoding="utf-8") == _page("emit-engine", "")


def test_mechanical_report_reads_every_mapped_row(repo):
    rows = mr._baseline_file_rows((repo / INDEX).read_text(encoding="utf-8"))
    unmapped_or_excluded = {"tools/u.py", "state/s.py", "coordinator_core/alpha/tests/test_a.py"}
    assert {path for path, _system in rows} == set(SOURCES) - unmapped_or_excluded


def test_crlf_files_keep_their_line_endings(tmp_path, monkeypatch):
    root = _fixture(tmp_path / "crlf", "\r\n")
    monkeypatch.chdir(root / "coordinator")
    assert regen.main(["--rebaseline"]) == 0
    _write(root, "coordinator/bin/new.py", "1\n")
    _commit(root)
    assert regen.main([]) == 0
    assert regen.main(["--check"]) == 0
    for rel, data in _atlas_bytes(root).items():
        assert data.count(b"\n") == data.count(b"\r\n"), rel
    assert b"operator-cli \xe2\x80\x94 4 files" in (root / INDEX).read_bytes()


def test_delta_writes_the_same_bytes_as_a_rebaseline(repo):
    # Without it git on Windows keeps mode 120000 when a plain file replaces the link.
    _git(repo, "config", "core.symlinks", "true")
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=b"a.py", check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},coordinator/bin/link.py")
    _git(repo, "commit", "-qm", "link")
    _write(repo, "coordinator/bin/link.py", "a.py\n")  # keep the worktree from re-adding a deletion
    _git(repo, "update-index", "--assume-unchanged", "coordinator/bin/link.py")
    assert regen.main(["--rebaseline"]) == 0
    assert "link.py" not in (repo / INDEX).read_text(encoding="utf-8")

    _git(repo, "update-index", "--no-assume-unchanged", "coordinator/bin/link.py")
    _write(repo, "coordinator/bin/link.py", "one\ntwo\na.py")
    _write(repo, "coordinator/bin/added.py", "1\n2\n")
    (repo / "bin/c.py").unlink()
    _write(repo, "coordinator/bin/a.py", "1\nchanged\n3\n")
    _write(repo, "coordinator_core/ops/flat.py", "")
    (repo / "coordinator_core/ops/memo/m.py").rename(repo / "coordinator_core/ops/memo/renamed.py")
    _write(repo, "coordinator_core/beta/b.py", "1\n2")
    _write(repo, "tools/u.py", "1\n")
    _commit(repo)
    assert _git(repo, "ls-files", "-s", "coordinator/bin/link.py").startswith("100644")
    assert regen.main([]) == 0
    delta = _atlas_bytes(repo)
    assert b"coordinator/bin/link.py -> operator-cli 3" in delta[INDEX]
    assert b"coordinator_core/ops/flat.py -> ops-flat 0" in delta[INDEX]
    assert regen.main(["--rebaseline"]) == 0
    assert _atlas_bytes(repo) == delta


def test_delta_opens_no_mapped_file_and_never_recounts_everything(repo, monkeypatch):
    _write(repo, "coordinator/bin/a.py", "1\n")
    _commit(repo)
    mapped = {os.path.realpath(repo / rel) for rel in SOURCES}
    real_open, real_git, commands = builtins.open, git_run.run_git, []

    def guarded(file, *args, **kwargs):
        if not isinstance(file, int) and os.path.realpath(file) in mapped:
            raise AssertionError(f"opened {file}")
        return real_open(file, *args, **kwargs)

    def recording(args, **kwargs):
        commands.append(args[2])
        return real_git(args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    monkeypatch.setattr(io, "open", guarded)
    monkeypatch.setattr(git_run, "run_git", recording)
    assert regen.main(["--check"]) == 1
    assert regen.main([]) == 0
    assert commands == ["merge-base", "diff-tree"] * 2


def _lose_commit_id(root):
    _edit(root, INDEX, "tracked files at commit ", "tracked files at ")


def _survey_block(root):
    text = (root / INDEX).read_text(encoding="utf-8")
    start = text.index("Recorded: ")
    _write(root, INDEX, text[:start] + text[text.index("\n", start) + 1 :])


def _bad_totals(root):
    _edit(root, INDEX, "Recorded: 9 mapped", "Recorded: 8 mapped")


def _unknown_commit(root):
    text = (root / INDEX).read_text(encoding="utf-8")
    commit = regen._BLOCK_COMMIT_RE.search(text)[1]
    _edit(root, INDEX, f"at commit {commit}", "at commit 0123456789ab")


def _rewritten_history(root):
    _write(root, "bin/c.py", "1\n2\n")
    _commit(root)
    assert regen.main([]) == 0
    _git(root, "commit", "-q", "--amend", "-m", "rewritten")


def _contradiction(root):
    _edit(root, INDEX, "bin/c.py -> operator-cli 1", "bin/gone.py -> operator-cli 1")
    _write(root, "bin/c.py", "1\n2\n")
    _commit(root)


def _binary(root):
    _write(root, "bin/c.py", "1\0\n")
    _commit(root)


@pytest.mark.parametrize(
    "spoil",
    [_lose_commit_id, _survey_block, _bad_totals, _unknown_commit, _rewritten_history, _contradiction, _binary],
)
def test_an_unusable_record_exits_2_names_rebaseline_and_writes_nothing(repo, capsys, spoil):
    _write(repo, "coordinator/bin/new.py", "1\n")
    _commit(repo)
    spoil(repo)
    before = _atlas_bytes(repo)
    for argv in (["--check"], []):
        capsys.readouterr()
        assert regen.main(argv) == 2
        assert "--rebaseline" in capsys.readouterr().err
    assert _atlas_bytes(repo) == before
    assert regen.main(["--rebaseline"]) == 0
    assert regen.main(["--check"]) == 0


def test_check_with_rebaseline_is_a_usage_error(repo):
    assert regen.main(["--check", "--rebaseline"]) == 2
