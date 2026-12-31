"""A recursive delete of a whole record folder is refused as soon as one file in it is not tracked, ignored or not;
any other folder keeps today's answer. Commands are question text; nothing runs them."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import pytest

from coordinator_core.bash_guards import _dc_git_probe, _dc_rm, _rm_untracked
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.session import core
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_IGNORES = "*.log\n*.pyc\n__pycache__/\nbuild/\nnode_modules/\ndocs/_build/\ndocs/out/\nstate/handoffs/\nstate/warp/*/raw/\nstate/scratch/\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, **no_console_creationflags())


def _put(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(root: Path, *tracked: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _put(root, ".gitignore", _IGNORES)
    for rel in tracked:
        _put(root, rel)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


@pytest.fixture
def records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.setattr(_rm_untracked, "_WALK_SECONDS", 20.0)
    monkeypatch.setattr(_rm_untracked, "PEER_ANSWER_SECONDS", 20.0)
    monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *_a, **_k: None)
    return _repo(
        tmp_path / "repo", "src/a.py", "docs/guide.md", "docs/plans/p.md", "state/sizings/s.yaml",
        "state/warp/run-1/plan.md", "state/reviews/r.md",
    )


def _reason(root: Path, command: str, tool: str = "Bash") -> Optional[str]:
    verdict: Any = envelope_of(
        _dc_rm.check_destructive_rm(command, session_id="asker", payload={"cwd": str(root), "tool_name": tool})
    )
    if verdict is None:
        return None
    hso = verdict["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


_HANDOFF = "state/handoffs/2026-12/h.md"


@pytest.mark.parametrize("command, tool", [
    ("rm -rf state", "Bash"),
    ("rm -rf ./state/", "Bash"),
    ("rm -rf state/*", "Bash"),
    ("cd state && rm -rf *", "Bash"),
    ("rm -rf state/handoffs", "Bash"),
    ("rm -rf src state", "Bash"),
    ("Remove-Item -Recurse -Force state", "PowerShell"),
    ("Remove-Item -Recurse -Force state\\handoffs", "PowerShell"),
])
def test_an_ignored_handoff_keeps_its_record_folder(records: Path, command: str, tool: str) -> None:
    _put(records, _HANDOFF)
    assert _HANDOFF in (_reason(records, command, tool) or "")


def test_one_ignored_file_among_many_tracked_is_enough(tmp_path: Path, records: Path) -> None:
    root = _repo(tmp_path / "many", *("state/sizings/s%03d.yaml" % n for n in range(300)))
    assert _reason(root, "rm -rf state/sizings") is None
    _put(root, "state/sizings/kept.log")
    assert "state/sizings/kept.log" in (_reason(root, "rm -rf state/sizings") or "")


def test_an_untracked_file_is_named_in_a_record_folder_and_elsewhere(records: Path) -> None:
    _put(records, "docs/plans/new.md")
    assert "docs/plans/new.md" in (_reason(records, "rm -rf docs") or "")
    _put(records, "src/deep/er/new.py")
    said = _reason(records, "rm -rf src") or ""
    assert "src/deep/er/new.py" in said and "uncommitted/untracked" in said


def test_a_whole_warp_folder_is_a_record_folder_and_one_run_is_not(records: Path) -> None:
    _put(records, "state/warp/run-1/raw/out.txt")
    assert "state/warp/run-1/raw/out.txt" in (_reason(records, "rm -rf state/warp") or "")
    assert _reason(records, "rm -rf state/warp/run-1") is None


@pytest.mark.parametrize("target", ["state", "docs", "state/sizings", "state/warp", "src"])
def test_a_folder_of_tracked_unchanged_files_may_go(records: Path, target: str) -> None:
    assert _reason(records, "rm -rf " + target) is None


@pytest.mark.parametrize("rel, target", [
    ("build/out/a.o", "build"),
    ("node_modules/p/i.js", "node_modules"),
    ("src/__pycache__/a.pyc", "src"),
    ("docs/__pycache__/conf.pyc", "docs"),
    ("docs/conf.pyc", "docs"),
    ("docs/_build/html/search.json", "docs"),
    ("docs/_build/html/index.html", "docs"),
    ("docs/out/deep/index.html", "docs"),
    ("state/scratch/x.log", "state/scratch"),
    ("state/scratch/x.log", "state"),
    ("state/mise-workflows/w.log", "state/mise-workflows"),
])
def test_ignored_files_that_are_no_records_may_go(records: Path, rel: str, target: str) -> None:
    _put(records, rel)
    assert _reason(records, "rm -rf " + target) is None


def test_docs_of_a_repository_without_records_may_lose_its_build_output(tmp_path: Path, records: Path) -> None:
    root = _repo(tmp_path / "plain", "docs/index.md", "src/a.py")
    _put(root, "docs/_build/index.html")
    assert _reason(root, "rm -rf docs") is None
    _put(root, "docs/draft.md")
    assert "docs/draft.md" in (_reason(root, "rm -rf docs") or "")


def test_a_record_file_in_an_ignored_docs_folder_keeps_docs(records: Path) -> None:
    _put(records, "docs/out/index.html")
    _put(records, "docs/out/deep/notes.md")
    assert "docs/out/deep/notes.md" in (_reason(records, "rm -rf docs") or "")


@pytest.mark.parametrize("first", ["docs", "src"])
def test_a_folder_named_first_leaves_state_its_own_time(
    records: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    _put(records, _HANDOFF)
    monkeypatch.setattr(_rm_untracked, "_WALK_SECONDS", 1.0)
    real = _rm_untracked.Untracked._walk

    def walk(self: Any, root: str, top: str, only: bool, deadline: float) -> Any:
        if top == first:
            time.sleep(1.2)
            return _rm_untracked.Walk(None, False)
        return real(self, root, top, only, deadline)

    monkeypatch.setattr(_rm_untracked.Untracked, "_walk", walk)
    assert _HANDOFF in (_reason(records, "rm -rf %s state" % first) or "")


def test_a_changed_tracked_file_is_still_refused(records: Path) -> None:
    _put(records, "src/a.py", "changed\n")
    assert "src/a.py" in (_reason(records, "rm -rf src") or "")


def test_the_override_allows_it(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(records, _HANDOFF)
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert _reason(records, "rm -rf state") is None


def _peer_claims(root: Path, path: str) -> None:
    from coordinator_core.session import touch_record

    assert core.init("peer-sess", cwd=str(root))
    touch_record.append_event(
        touch_record.sink_path(hub_for_common(root / ".git") / "peer-sess"),
        session_id="peer-sess", agent_id=None, verb=touch_record.VERB_TOUCH, path=path,
    )


def test_a_peers_ignored_file_with_a_staged_removal_is_still_theirs(
    tmp_path: Path, records: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "staged"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _put(root, ".gitignore", "*.log\n")
    _put(root, "d/x.log")
    _git(root, "add", ".gitignore")
    _git(root, "add", "-f", "d/x.log")
    _git(root, "commit", "-qm", "seed")
    _git(root, "rm", "-q", "--cached", "d/x.log")
    _peer_claims(root, "d/x.log")
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert "LIVE peer session peer-sess" in (_reason(root, "rm -rf d") or "")


@pytest.mark.parametrize("claimed", ["src/sub/f.py", "src/pkg", "src/A.py"])
def test_a_peers_clean_path_is_no_reason(records: Path, monkeypatch: pytest.MonkeyPatch, claimed: str) -> None:
    """A file of a repository inside this one, a folder, and another spelling: git status lists none of them."""
    _put(records, "src/pkg/m.py")
    _git(records, "add", "src/pkg")
    _git(records, "commit", "-qm", "pkg")
    _repo(records / "src" / "sub", "f.py")
    _git(records, "-c", "advice.addEmbeddedRepo=false", "add", "src/sub")
    _git(records, "commit", "-qm", "sub")
    _put(records, "src/new.py")
    _peer_claims(records, claimed)
    assert "src/new.py" in (_reason(records, "rm -rf src") or "")
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert _reason(records, "rm -rf src") is None


@pytest.mark.parametrize("override", [False, True])
def test_a_live_peers_claim_is_said_first(records: Path, monkeypatch: pytest.MonkeyPatch, override: bool) -> None:
    _put(records, _HANDOFF)
    _put(records, "state/sizings/theirs.yaml")
    _peer_claims(records, "state/sizings/theirs.yaml")
    if override:
        monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert "LIVE peer session peer-sess" in (_reason(records, "rm -rf state") or "")


@pytest.mark.deliberate_wall_clock(reason="the lookup sleeps; the refusal must not wait for it")
@pytest.mark.parametrize("target, found", [("state", _HANDOFF), ("src", "src/new.py")])
def test_a_slow_peer_lookup_delays_no_refusal_and_is_not_skipped_by_the_override(
    records: Path, monkeypatch: pytest.MonkeyPatch, target: str, found: str
) -> None:
    _put(records, found)
    monkeypatch.setattr(_dc_rm, "_rm_peer_claim_of", lambda *_a, **_k: time.sleep(2.0) or "peer-sess")
    monkeypatch.setattr(_rm_untracked, "PEER_ANSWER_SECONDS", 0.2)
    started = time.monotonic()
    said = _reason(records, "rm -rf " + target) or ""
    assert time.monotonic() - started < 1.8
    assert found in said and "LIVE peer" not in said
    monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
    assert "LIVE peer session peer-sess" in (_reason(records, "rm -rf " + target) or "")


def _count_git(monkeypatch: pytest.MonkeyPatch) -> list:
    asked: list = []
    real = _dc_git_probe._run_git
    monkeypatch.setattr(_dc_git_probe, "_run_git", lambda args, *a, **k: asked.append(args) or real(args, *a, **k))
    return asked


def test_a_refused_record_folder_starts_no_git(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(records, _HANDOFF)
    asked = _count_git(monkeypatch)
    assert _reason(records, "rm -rf state")
    assert asked == []


def test_an_untracked_file_found_by_the_walk_saves_the_status(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(records, "src/new.py")
    asked = _count_git(monkeypatch)
    assert _reason(records, "rm -rf src")
    assert not [args for args in asked if "status" in args]


def test_a_walk_out_of_time_is_not_a_silent_allow(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_rm_untracked, "_WALK_SECONDS", 0.0)
    _dc_git_probe._git_probe_unanswered.set(False)
    _dc_git_probe._records_unread.set(False)
    assert _reason(records, "rm -rf state") is None
    assert _dc_git_probe._records_unread.get() and not _dc_git_probe._git_probe_unanswered.get()
    _dc_git_probe._records_unread.set(False)


def test_a_status_out_of_time_is_not_clean(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = _dc_git_probe._run_git
    monkeypatch.setattr(
        _dc_git_probe, "_run_git", lambda args, *a, **k: (-1, "") if "status" in args else real(args, *a, **k)
    )
    assert "git status failed" in (_reason(records, "rm -rf src") or "")


@pytest.mark.deliberate_wall_clock(reason="git sleeps; the limit must end it")
def test_the_git_process_itself_ends_at_its_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The child stands in for a slow git and would leave a file behind if it outlived its limit."""
    from coordinator_core.git import run

    late = tmp_path / "late"
    code = "import sys, time; time.sleep(3); open(sys.argv[1], 'w').close()"
    monkeypatch.setattr(run, "_GIT_EXE", sys.executable)
    started = time.monotonic()
    assert _dc_git_probe._run_git(["-c", code, str(late)], timeout=0.5) == (-1, "")
    assert time.monotonic() - started < 2.5
    time.sleep(3.5)
    assert not late.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="the redirector is Git for Windows'")
def test_the_probe_starts_git_itself_and_not_the_redirector(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import run

    seen: list = []
    monkeypatch.setattr(run, "_GIT_EXE", "C:/real/git.exe")
    monkeypatch.setattr(
        _dc_git_probe.subprocess, "run",
        lambda argv, **_k: seen.append(argv[0]) or subprocess.CompletedProcess(argv, 1, stdout="", stderr=""),
    )
    _dc_git_probe._run_git(["status"])
    _dc_git_probe._batch_show_index_blobs(["a"], None)
    assert seen == ["C:/real/git.exe"] * 2
