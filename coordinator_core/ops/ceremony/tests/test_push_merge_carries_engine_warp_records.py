"""Push-ladder merge recovery carries dirty engine-owned state/warp records."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.contract import apply_base
from coordinator_core.ops.ceremony import push as push_mod
from coordinator_core.ops.ceremony.git_native import GitResult
from coordinator_core.ops.ceremony.tests.test_push_reject_landed_by_peer import (
    _git,
    _init_repo_with_upstream,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_RECORD = "state/warp/run-1/halted.json"
_ASK_RUN = "state/warp/ask-20261119T193447-470c77"
_REQUIREMENTS = f"{_ASK_RUN}/requirements.md"
_LOCAL_REQUIREMENTS = b"# Local requirements\r\n\r\n- Retain this rewrite.\r\n"
_NOTE = "docs/note.md"
_AMBIENT_GIT_REPO_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
)


@pytest.fixture(autouse=True)
def _hermetic_git_and_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut every ambient input the merge reads: repo-pointing git env a sibling
    test or hook leaked, the host's global git config, and the post-merge
    ledger append (it resolves the ambient session id and writes outside the
    repo under test)."""
    for var in _AMBIENT_GIT_REPO_VARS:
        monkeypatch.delenv(var, raising=False)
    empty_config = tmp_path.parent / (tmp_path.name + "-gitconfig")
    empty_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(apply_base, "record_ledger_entry", lambda *a, **k: None)


def _commit_file(repo: Path, rel: str, text: str, msg: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(["add", "--", rel], repo)
    _git(["commit", "-q", "-m", msg], repo)


def _setup(tmp_path: Path, upstream_edits: tuple[str, ...] = (_RECORD,)) -> Path:
    repo = _init_repo_with_upstream(tmp_path)
    for rel in dict.fromkeys((_RECORD, _NOTE, *upstream_edits)):
        _commit_file(repo, rel, "v1", "initial " + rel)
    _git(["push", "-q", "origin", "work/x"], repo)
    other = tmp_path / "other"
    _git(["clone", "-q", str(tmp_path / "origin.git"), str(other)], tmp_path)
    _git(["config", "user.email", "t@t.example"], other)
    _git(["config", "user.name", "t"], other)
    _git(["checkout", "-q", "work/x"], other)
    for rel in upstream_edits:
        _commit_file(other, rel, "upstream", "upstream edit " + rel)
    _git(["push", "-q", "origin", "work/x"], other)
    _commit_file(repo, "ours.txt", "unpublished", "ours")
    _git(["fetch", "-q", "origin"], repo)
    return repo


def _merge(repo: Path):
    return push_mod._rebase_onto_fetched_ref(repo, "origin/work/x", "work/x")


def test_dirty_warp_record_the_merge_changes_is_carried(tmp_path: Path) -> None:
    repo = _setup(tmp_path)
    (repo / _RECORD).write_text("local rewrite", encoding="utf-8")

    code, reason = _merge(repo)

    assert code == 0, reason
    assert (repo / _RECORD).read_text(encoding="utf-8") == "local rewrite"
    upstream = _git(["rev-parse", "origin/work/x"], repo).strip()
    assert _git(["rev-parse", "HEAD^2"], repo).strip() == upstream


def test_dirty_non_warp_path_is_published_without_the_worktree(tmp_path: Path) -> None:
    repo = _setup(tmp_path, (_NOTE,))
    (repo / _NOTE).write_text("local edit", encoding="utf-8")
    head_before = _git(["rev-parse", "HEAD"], repo).strip()

    code, reason = _merge(repo)

    assert code == 0, reason
    assert reason.startswith(push_mod._PUBLISHED_WITHOUT_WORKTREE)
    assert _git(["rev-parse", "HEAD"], repo).strip() == head_before
    assert (repo / _NOTE).read_text(encoding="utf-8") == "local edit"


def test_update_ref_failure_restores_local_record_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup(tmp_path)
    (repo / _RECORD).write_text("local rewrite", encoding="utf-8")
    head_before = _git(["rev-parse", "HEAD"], repo).strip()
    monkeypatch.setattr(
        push_mod.git_native,
        "update_ref",
        lambda *a, **k: GitResult(returncode=1, stdout="", stderr="refused"),
    )

    code, reason = _merge(repo)

    assert code != 0
    assert "update-ref" in reason
    assert _git(["rev-parse", "HEAD"], repo).strip() == head_before
    assert (repo / _RECORD).read_text(encoding="utf-8") == "local rewrite"


def test_warp_record_bytes_survive_another_dirty_path(tmp_path: Path) -> None:
    repo = _setup(tmp_path, (_RECORD, _NOTE))
    (repo / _RECORD).write_text("local rewrite", encoding="utf-8")
    (repo / _NOTE).write_text("local edit", encoding="utf-8")
    head_before = _git(["rev-parse", "HEAD"], repo).strip()

    code, reason = _merge(repo)

    assert code == 0, reason
    assert reason.startswith(push_mod._PUBLISHED_WITHOUT_WORKTREE)
    assert _git(["rev-parse", "HEAD"], repo).strip() == head_before
    assert (repo / _RECORD).read_text(encoding="utf-8") == "local rewrite"
    assert (repo / _NOTE).read_text(encoding="utf-8") == "local edit"


def test_tracked_requirements_overlap(tmp_path: Path) -> None:
    repo = _setup(tmp_path, (_REQUIREMENTS,))
    (repo / _REQUIREMENTS).write_bytes(_LOCAL_REQUIREMENTS)
    upstream = _git(["rev-parse", "origin/work/x"], repo).strip()

    code, reason = _merge(repo)

    assert code == 0, reason
    assert _git(["rev-parse", "HEAD^2"], repo).strip() == upstream
    assert (repo / _REQUIREMENTS).read_bytes() == _LOCAL_REQUIREMENTS


@pytest.mark.parametrize("blocked_path", [
    _NOTE,
    f"{_ASK_RUN}/unknown.md",
    f"{_ASK_RUN}/nested/requirements.md",
])
def test_requirements_bytes_survive_refusal_on_other_dirty_path(
    tmp_path: Path, blocked_path: str
) -> None:
    repo = _setup(tmp_path, (_REQUIREMENTS, blocked_path))
    (repo / _REQUIREMENTS).write_bytes(_LOCAL_REQUIREMENTS)
    (repo / blocked_path).write_bytes(b"local edit\r\n")
    head_before = _git(["rev-parse", "HEAD"], repo).strip()

    code, reason = _merge(repo)

    assert code == 0, reason
    assert reason.startswith(push_mod._PUBLISHED_WITHOUT_WORKTREE)
    assert blocked_path in reason
    assert _git(["rev-parse", "HEAD"], repo).strip() == head_before
    assert (repo / _REQUIREMENTS).read_bytes() == _LOCAL_REQUIREMENTS
    assert (repo / blocked_path).read_bytes() == b"local edit\r\n"


def test_unreadable_requirements_is_never_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _setup(tmp_path, (_REQUIREMENTS,))
    record = repo / _REQUIREMENTS
    record.write_bytes(_LOCAL_REQUIREMENTS)
    head_before = _git(["rev-parse", "HEAD"], repo).strip()
    read_bytes = Path.read_bytes

    def deny_record_read(path: Path) -> bytes:
        if path == record:
            raise PermissionError("record unreadable")
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_record_read)
        code, reason = _merge(repo)

    assert code == 0, reason
    assert reason.startswith(push_mod._PUBLISHED_WITHOUT_WORKTREE)
    assert _REQUIREMENTS in reason and "not uptodate" in reason
    assert _git(["rev-parse", "HEAD"], repo).strip() == head_before
    assert record.read_bytes() == _LOCAL_REQUIREMENTS


def test_requirements_write_back_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _setup(tmp_path, (_REQUIREMENTS,))
    record = repo / _REQUIREMENTS
    record.write_bytes(_LOCAL_REQUIREMENTS)
    write_bytes = Path.write_bytes

    def deny_record_write(path: Path, data: bytes) -> int:
        if path == record:
            raise PermissionError("record unwritable")
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", deny_record_write)
    code, reason = _merge(repo)

    assert code != 0
    assert _REQUIREMENTS in reason
    assert f"could not restore local run record {_REQUIREMENTS}" in capsys.readouterr().err


def test_merging_an_upstream_untrack_commit_keeps_the_file_on_disk(tmp_path: Path) -> None:
    repo = _setup(tmp_path)
    other = tmp_path / "other"
    before = (repo / _NOTE).read_bytes()
    _git(["rm", "-q", "--cached", "--", _NOTE], other)
    _git(["commit", "-q", "-m", f"untrack the note\n\nUntracks: {_NOTE}"], other)
    _git(["push", "-q", "origin", "work/x"], other)
    _git(["fetch", "-q", "origin"], repo)

    code, reason = _merge(repo)

    assert code == 0, reason
    assert _git(["ls-files", "--", _NOTE], repo).strip() == ""
    assert (repo / _NOTE).read_bytes() == before
