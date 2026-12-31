"""review.prep freezes the run's own journaled hunks of a shared file beside an unjournaled foreign hunk.

The foreign hunk sits far from the run's edits, so the diff against HEAD is too coarse to split and no
blob recorded by the run or its lineage equals the file's bytes (``own_hunk_candidate.candidate`` refuses
COARSE). The run's own-edit journal replayed on HEAD is the only own-delta evidence; a journal that does
not replay onto the tree keeps the ``no own delta frozen`` halt.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, own_hunk_candidate
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261218T121459-aa11bb"
PEER = "warp-2026-12-18-1bba15-1-peer-run-20261218T120000-417cc6"
SESSION = "sess-own"
SHARED = "pkg/tests/test_shared.py"
NLINES = 300
BASE_LINES = [f"ENTRY_{i:03d} = 'seed'" for i in range(1, NLINES + 1)]
OWN_ONE = "ENTRY_001 = 'own-one'"
OWN_TWO = "ENTRY_003 = 'own-two'"
FOREIGN = f"ENTRY_{NLINES:03d} = 'foreign'"
NO_DELTA = "review.prep: no own delta frozen"


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _bytes(lines: list, eol: str) -> bytes:
    return (eol.join(lines) + eol).encode("utf-8")


def _make_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eol: str, lines: list) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / SHARED).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / SHARED).write_bytes(_bytes(lines, eol))
    (tmp_path / "docs/plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs/plans/p.md").write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    run_dir = record_dir(tmp_path, RUN)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"review_declared_paths": [SHARED]}), encoding="utf-8")
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {SHARED: PEER})
    return tmp_path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _make_repo(tmp_path, monkeypatch, "\n", BASE_LINES)


@pytest.fixture
def crlf_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = _make_repo(tmp_path, monkeypatch, "\n", BASE_LINES)
    _git(repo, "config", "core.autocrlf", "true")
    return repo


def _journal(repo: Path, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(repo, RUN), SHARED, own_edit_journal.KIND_EDIT, old, new, run_id=RUN)


def _worktree(repo: Path, lines: list, eol: str = "\n") -> None:
    (repo / SHARED).write_bytes(_bytes(lines, eol))


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
        },
        repo,
    )


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _own_and_foreign() -> list:
    lines = list(BASE_LINES)
    lines[0], lines[2], lines[-1] = OWN_ONE, OWN_TWO, FOREIGN
    return lines


def _assert_candidate_is_coarse(repo: Path) -> None:
    head = _git(repo, "show", f"HEAD:{SHARED}").encode("utf-8")
    tree = (repo / SHARED).read_bytes().replace(b"\r\n", b"\n")
    res = own_hunk_candidate.candidate(repo, RUN, SHARED, head, tree, declared=True)
    assert res.get("refused") == own_hunk_candidate.COARSE, res


def _journal_both_edits(repo: Path) -> None:
    _journal(repo, BASE_LINES[0], OWN_ONE)
    _journal(repo, BASE_LINES[2], OWN_TWO)


def test_own_journaled_hunks_are_frozen_without_the_unjournaled_foreign_hunk(repo: Path) -> None:
    _journal_both_edits(repo)
    _worktree(repo, _own_and_foreign())
    _assert_candidate_is_coarse(repo)

    reply = _prep(repo)

    assert reply["error"] is None, reply
    assert [f for s in reply["slices"] for f in s["files"]] == [SHARED], reply
    frozen = _frozen(reply)
    assert f"+{OWN_ONE}" in frozen and f"+{OWN_TWO}" in frozen
    assert f"-{BASE_LINES[0]}" in frozen and f"-{BASE_LINES[2]}" in frozen
    assert FOREIGN not in frozen
    assert FOREIGN not in Path(reply["whole_diff_path"]).read_text(encoding="utf-8")


def test_the_same_holds_on_a_crlf_checkout(crlf_repo: Path) -> None:
    _journal_both_edits(crlf_repo)
    _worktree(crlf_repo, _own_and_foreign(), "\r\n")
    _assert_candidate_is_coarse(crlf_repo)

    reply = _prep(crlf_repo)

    assert reply["error"] is None, reply
    assert [f for s in reply["slices"] for f in s["files"]] == [SHARED], reply
    frozen = _frozen(reply)
    assert OWN_ONE in frozen and OWN_TWO in frozen
    assert FOREIGN not in frozen


def test_a_journaled_edit_missing_from_the_tree_keeps_the_halt(repo: Path) -> None:
    _journal_both_edits(repo)
    lines = _own_and_foreign()
    lines[2] = BASE_LINES[2]
    _worktree(repo, lines)
    _assert_candidate_is_coarse(repo)

    reply = _prep(repo)

    assert str(reply["error"]).startswith(NO_DELTA), reply
    assert SHARED in reply["unfrozen_paths"], reply
    assert reply["slices"] == [] or FOREIGN not in _frozen(reply), reply


def test_a_journaled_deletion_whose_old_text_the_foreign_hunk_restored_keeps_the_halt(repo: Path) -> None:
    _journal(repo, BASE_LINES[0], OWN_ONE)
    _journal(repo, BASE_LINES[1] + "\n", "")
    lines = list(BASE_LINES)
    lines[0], lines[-1] = OWN_ONE, FOREIGN
    _worktree(repo, lines)
    _assert_candidate_is_coarse(repo)

    reply = _prep(repo)

    assert str(reply["error"]).startswith(NO_DELTA), reply
    assert SHARED in reply["unfrozen_paths"], reply


def test_a_hunk_proved_foreign_by_a_halted_peer_record_is_still_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = BASE_LINES[:20]
    repo = _make_repo(tmp_path, monkeypatch, "\n", base)
    peer_lines = [*base[:-1], "ENTRY_020 = 'peer'"]
    blob = git_objects.write_object(
        resolve_git_common_dir(repo), b"blob", _bytes(peer_lines, "\n")
    )
    peer_dir = record_dir(repo, PEER)
    peer_dir.mkdir(parents=True, exist_ok=True)
    (peer_dir / "touched-blobs.json").write_text(
        json.dumps({SHARED: {"base": _git(repo, "rev-parse", "HEAD").strip(), "run": blob}}), encoding="utf-8"
    )
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {SHARED: PEER})
    _worktree(repo, peer_lines)

    reply = _prep(repo)

    assert reply["slices"] == [], reply
    assert not reply.get("whole_diff_path") or "'peer'" not in Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
