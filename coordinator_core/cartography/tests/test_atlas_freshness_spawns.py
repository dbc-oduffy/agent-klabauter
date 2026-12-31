"""Real-git tests for atlas_freshness: recount, page_corrections and apply_repair."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.cartography import atlas_freshness as af
from coordinator_core.cartography.atlas_freshness import (
    RepairPlan,
    apply_repair,
    page_corrections,
    read_acted,
    recount,
)
from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_FILE_INDEX = """\
---
last_mapped: 2026-08-06
---

# File index

## Directory → system

### cartography — atlas tooling

`coordinator_core/cartography/`
"""

_PAGE = "docs/architecture/systems/cartography.md"
_PAGE_TEXT = "---\nsystem: cartography\nfiles: 7\nlines: 10\n---\n\n# cartography\n\nprose 7 files\n"
_DISPATCH_PAGE = "docs/architecture/systems/dispatch-emit.md"
_INSTALL_PAGE = "docs/architecture/systems/install-substrate.md"


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))


def _atlas(root: Path) -> None:
    _write(root, "docs/architecture/file-index.md", _FILE_INDEX)
    _write(root, _PAGE, _PAGE_TEXT)


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _commit(root: Path) -> str:
    if not (root / ".git").is_dir():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "seed")
    return _git(root, "rev-parse", "HEAD")


def _page(system: str, files: int) -> str:
    return f"---\nsystem: {system}\nfiles: {files}\n---\n\n# {system}\n"


def _counted_repo(root: Path) -> str:
    _atlas(root)
    _write(root, _DISPATCH_PAGE, _page("dispatch-emit", 0))
    _write(root, _INSTALL_PAGE, _page("install-substrate", 2))
    for rel in (
        "coordinator_core/cartography/a.py",
        "coordinator_core/cartography/b.py",
        "coordinator_core/cartography/tests/test_a.py",
        "coordinator_core/cartography/readme.md",
        "coordinator_core/ops/dispatch_emit/x.py",
        "scripts/setup.py",
        "drive_root_write_guard.py",
        "unmapped/y.py",
    ):
        _write(root, rel, "x = 1\n")
    return _commit(root)


@pytest.fixture
def no_process(monkeypatch):
    """Call the returned function after fixture setup: any later process start fails."""

    def _arm() -> None:
        def _boom(*a, **k):
            raise AssertionError("process started")

        monkeypatch.setattr(subprocess, "Popen", _boom)
        monkeypatch.setattr(af, "run_git", _boom)

    return _arm


def test_recount_counts_the_commit_tree(tmp_path):
    sha = _counted_repo(tmp_path)
    assert recount(tmp_path, sha) == {_PAGE: 2, _DISPATCH_PAGE: 1, _INSTALL_PAGE: 2}


def test_recount_applies_additions_and_removals(tmp_path):
    sha = _counted_repo(tmp_path)
    got = recount(
        tmp_path,
        sha,
        added=["coordinator_core/cartography/c.py", "coordinator_core\\ops\\dispatch_emit\\z.py"],
        removed=["coordinator_core/cartography/a.py", "coordinator_core/cartography/b.py"],
    )
    assert got == {_PAGE: 1, _DISPATCH_PAGE: 2, _INSTALL_PAGE: 2}


def test_recount_ignores_the_index_and_the_working_copy(tmp_path):
    sha = _counted_repo(tmp_path)
    _write(tmp_path, "coordinator_core/cartography/staged.py", "x = 1\n")
    _git(tmp_path, "add", "coordinator_core/cartography/staged.py")
    _write(tmp_path, "docs/architecture/file-index.md", "# rewritten, no table\n")
    _write(tmp_path, _PAGE, "no frontmatter\n")
    assert recount(tmp_path, sha) == {_PAGE: 2, _DISPATCH_PAGE: 1, _INSTALL_PAGE: 2}


def test_recount_uses_an_ordered_prefix_atlas(tmp_path):
    _write(
        tmp_path,
        "docs/architecture/file-index.md",
        "## Directory → system rules\n\n| # | prefix | system |\n|---|---|---|\n| 1 | `coordinator/lib/` | lib |\n",
    )
    _write(tmp_path, "docs/architecture/systems/lib.md", _page("lib", 0))
    _write(tmp_path, "coordinator/lib/setup.md", "x\n")
    _write(tmp_path, "coordinator/lib/tests/helper.py", "x\n")
    sha = _commit(tmp_path)
    assert recount(tmp_path, sha) == {"docs/architecture/systems/lib.md": 1}


def test_recount_is_none_when_the_commit_cannot_be_read(tmp_path):
    _counted_repo(tmp_path)
    assert recount(tmp_path, "0" * 40) is None
    assert page_corrections(tmp_path, "0" * 40, [], []) is None


def test_recount_is_none_when_the_listing_fails(tmp_path, monkeypatch):
    sha = _counted_repo(tmp_path)
    monkeypatch.setattr(af, "run_git", lambda *a, **k: GitResult(-1, "", "", True))
    assert recount(tmp_path, sha) is None
    assert page_corrections(tmp_path, sha, [], []) is None


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({"a.py": "x\n"}, id="no-atlas"),
        pytest.param(
            {"docs/architecture/file-index.md": "## Directory → system rules\n", _PAGE: _PAGE_TEXT},
            id="atlas-unreadable",
        ),
        pytest.param(
            {"docs/architecture/file-index.md": "# File index\n", _PAGE: _PAGE_TEXT}, id="zero-rules"
        ),
        pytest.param(
            {"docs/architecture/file-index.md": _FILE_INDEX, _PAGE: "---\nsystem: cartography\n---\n"},
            id="no-files-line",
        ),
        pytest.param({"docs/architecture/file-index.md": _FILE_INDEX}, id="no-pages"),
    ],
)
def test_nothing_to_count_is_empty_and_starts_no_process(tmp_path, no_process, files):
    for rel, text in files.items():
        _write(tmp_path, rel, text)
    sha = _commit(tmp_path)
    no_process()
    assert recount(tmp_path, sha) == {}
    assert page_corrections(tmp_path, sha, [], []) == af.Corrections({}, {})


def test_page_corrections_returns_only_wrong_pages_built_from_the_parent(tmp_path):
    sha = _counted_repo(tmp_path)
    _write(tmp_path, _PAGE, _PAGE_TEXT + "peer's uncommitted prose\n")
    got = page_corrections(tmp_path, sha, ["coordinator_core/cartography/c.py"], [])
    assert got.counts == {_PAGE: 3, _DISPATCH_PAGE: 1, _INSTALL_PAGE: 2}
    assert got.pages == {
        _PAGE: _PAGE_TEXT.replace("files: 7", "files: 3").encode(),
        _DISPATCH_PAGE: _page("dispatch-emit", 1).encode(),
    }


def test_page_corrections_skips_named_pages_but_still_counts_them(tmp_path):
    sha = _counted_repo(tmp_path)
    got = page_corrections(tmp_path, sha, [], [], skip=[_PAGE])
    assert got.counts[_PAGE] == 2
    assert list(got.pages) == [_DISPATCH_PAGE]


def test_page_corrections_preserves_crlf(tmp_path):
    crlf = _PAGE_TEXT.replace("\n", "\r\n")
    _write(tmp_path, "docs/architecture/file-index.md", _FILE_INDEX)
    _write(tmp_path, _PAGE, crlf)
    sha = _commit(tmp_path)
    got = page_corrections(tmp_path, sha, [], [])
    assert got.pages == {_PAGE: crlf.replace("files: 7", "files: 0").encode()}


def test_apply_repair_rewrites_only_files_line(tmp_path):
    _atlas(tmp_path)
    _commit(tmp_path)
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 9)]) == [_PAGE]
    assert (tmp_path / _PAGE).read_text(encoding="utf-8") == _PAGE_TEXT.replace("files: 7", "files: 9")


def test_apply_repair_leaves_a_correct_page_alone(tmp_path):
    _atlas(tmp_path)
    _commit(tmp_path)
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 7)]) == []


def test_apply_repair_preserves_crlf(tmp_path):
    crlf = _PAGE_TEXT.replace("\n", "\r\n")
    _atlas(tmp_path)
    _write(tmp_path, _PAGE, crlf)
    _commit(tmp_path)
    apply_repair(tmp_path, [RepairPlan(_PAGE, 6)])
    assert (tmp_path / _PAGE).read_bytes() == crlf.replace("files: 7", "files: 6").encode()


def test_apply_repair_skips_dirty_page_and_records_page_dirty(tmp_path):
    _atlas(tmp_path)
    _commit(tmp_path)
    peer_edit = _PAGE_TEXT + "peer's uncommitted prose\n"
    _write(tmp_path, _PAGE, peer_edit)
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 8)]) == []
    assert (tmp_path / _PAGE).read_text(encoding="utf-8") == peer_edit
    assert read_acted(tmp_path)[_PAGE].kind == "page_dirty"


def test_apply_repair_settles_a_stat_mismatch_by_content(tmp_path, no_process):
    _atlas(tmp_path)
    _commit(tmp_path)
    blob = _git(tmp_path, "rev-parse", f"HEAD:{_PAGE}")
    # `--cacheinfo` records a zeroed stat, as a splice does for a derived page.
    _git(tmp_path, "update-index", "--cacheinfo", f"100644,{blob},{_PAGE}")
    no_process()
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 8)]) == [_PAGE]


def test_apply_repair_does_not_spawn(tmp_path, no_process):
    _atlas(tmp_path)
    _commit(tmp_path)
    no_process()
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 8)]) == [_PAGE]
