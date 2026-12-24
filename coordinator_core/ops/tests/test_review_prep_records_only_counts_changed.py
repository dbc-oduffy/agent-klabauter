"""review.prep over record-only paths still names and counts the declared files that differ from base."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-own"
NEW = "docs/wiki/new.md"
EDITED = "docs/wiki/edited.md"
GONE = "docs/wiki/gone.md"
SAME = "docs/wiki/same.md"
STATE = "state/run-evidence/ask-x/evidence.md"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    for rel, text in (
        (EDITED, "a\n"),
        (GONE, "b\n"),
        (SAME, "c\n"),
        ("docs/plans/p.md", "---\nplan_id: pln-test-1\n---\n\n# p\n"),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _write(repo: Path, rel: str, text: str = "x\n") -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


def _prep(repo: Path, paths: list, **kw) -> dict:
    return rp.review_prep(
        repo, base=_head(repo), paths=paths, slice_prefix="prep-c", plan_path="docs/plans/p.md",
        session_id=SESSION, **kw,
    )


def test_an_untracked_declared_markdown_file_counts_as_product_and_is_named(repo):
    _write(repo, NEW)
    reply = _prep(repo, [NEW])
    assert reply["error"] is None
    assert reply["review_skip"] == {"kind": "records-only", "paths": [NEW]}
    assert reply["product_files"] == 1
    assert reply["changed_declared"] == [NEW]
    assert reply["slices"] == []


def test_the_handler_reply_for_an_untracked_declared_markdown_file_carries_the_count(repo, monkeypatch):
    stub_own_write_claims(monkeypatch, SESSION)
    _write(repo, NEW)
    reply = rp._handler(
        {"base": _head(repo), "worktree": True, "paths": [NEW], "slice_prefix": "prep-h",
         "plan_path": "docs/plans/p.md", "session_id": SESSION},
        repo,
    )
    assert reply["error"] is None
    assert reply["product_files"] == 1
    assert reply["changed_declared"] == [NEW]


def test_a_modified_tracked_declared_file_counts(repo):
    _write(repo, EDITED, "a2\n")
    reply = _prep(repo, [EDITED])
    assert (reply["product_files"], reply["changed_declared"]) == (1, [EDITED])


def test_a_deleted_tracked_declared_file_counts(repo):
    (repo / GONE).unlink()
    reply = _prep(repo, [GONE])
    assert (reply["product_files"], reply["changed_declared"]) == (1, [GONE])


def test_an_unchanged_declared_file_counts_zero_and_names_nothing(repo):
    reply = _prep(repo, [SAME])
    assert reply["error"] is None
    assert (reply["product_files"], reply["changed_declared"]) == (0, [])
    assert reply["review_skip"]["kind"] == "records-only"


def test_a_declared_directory_expands_to_its_changed_members(repo):
    _write(repo, NEW)
    _write(repo, STATE)
    _write(repo, "state/run-evidence/ask-x/family-stage-result.json", "{}\n")
    reply = _prep(repo, ["state/run-evidence/ask-x/", NEW])
    assert reply["error"] is None
    assert reply["changed_declared"] == sorted([NEW, STATE, "state/run-evidence/ask-x/family-stage-result.json"])
    assert reply["product_files"] == 1


def test_a_bookkeeping_path_is_named_but_not_counted(repo):
    _write(repo, STATE)
    _write(repo, NEW)
    reply = _prep(repo, [STATE, NEW])
    assert reply["changed_declared"] == sorted([NEW, STATE])
    assert reply["product_files"] == 1


def test_only_a_bookkeeping_path_changed_counts_zero_and_names_it(repo):
    _write(repo, STATE)
    reply = _prep(repo, [STATE])
    assert (reply["product_files"], reply["changed_declared"]) == (0, [STATE])


def test_a_peer_held_declared_path_is_neither_named_nor_counted(repo):
    _write(repo, NEW)
    _write(repo, EDITED, "a2\n")
    reply = _prep(repo, [NEW, EDITED], peer_held=[EDITED])
    assert reply["changed_declared"] == [NEW]
    assert reply["product_files"] == 1
    assert reply["peer_held"] == [EDITED]


def test_an_undeclared_sibling_file_is_in_neither_the_count_nor_the_list(repo):
    _write(repo, NEW)
    _write(repo, "docs/wiki/undeclared.md")
    reply = _prep(repo, [NEW])
    assert reply["changed_declared"] == [NEW]
    assert reply["product_files"] == 1


def test_range_mode_counts_only_the_committed_range(repo):
    base = _head(repo)
    _write(repo, NEW)
    _git(repo, "add", NEW)
    _git(repo, "commit", "-q", "-m", "add new")
    head = _head(repo)
    _write(repo, EDITED, "uncommitted\n")
    reply = rp.review_prep(
        repo, base=base, head=head, paths=[NEW, EDITED], slice_prefix="prep-r",
        plan_path="docs/plans/p.md", session_id=SESSION,
    )
    assert reply["basis"] == "range"
    assert reply["changed_declared"] == [NEW]
    assert reply["product_files"] == 1


def test_a_git_failure_is_a_refusal_never_a_zero_count(repo, monkeypatch):
    _write(repo, NEW)

    class _Bad:
        returncode = 128
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(rp, "run_git", lambda *a, **k: _Bad())
    reply = _prep(repo, [NEW])
    assert reply["error"]
    assert reply["product_files"] == 0
    assert not reply.get("review_skip")
