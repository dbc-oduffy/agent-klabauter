"""`scratch_input_advisory_gate`: at most one `[scratch-input]` line per commit, never a refusal."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core import run_scratch, scratch_reads
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_gates, commit_v2, hand_land
from coordinator_core.ops.session import safe_commit_offer
from coordinator_core.session import core, scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

_MEMO = 'detector = make(model_asset_path="scratch/likeness/models/face_landmarker.task")\n'
_SELF_MADE = 'open("scratch/own/a.json", "w").write("{}")\nopen("scratch/own/a.json").read()\n'


@pytest.fixture(autouse=True)
def _pinned_scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "machine-scratch"))


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _commit(root: Path, **extra) -> dict:
    params = {"message": "add detector", "paths": ["a.py"], **extra}
    return commit_v2._handler(params, repo_root=root / ".git")


def _scratch_lines(lines) -> list:
    return [line for line in lines or [] if line.startswith("[scratch-input]")]


def _gate(files: dict) -> commit_gates.GateOutcome:
    return commit_gates.scratch_input_advisory_gate("/repo", list(files), files.get)


def test_a_commit_lands_and_warns_once(repo: Path) -> None:
    (repo / "a.py").write_text(_MEMO, encoding="utf-8")
    before = _git(repo, "rev-parse", "HEAD")

    out = _commit(repo)

    assert _git(repo, "rev-parse", "HEAD") != before, out
    lines = _scratch_lines(out.get("warnings"))
    assert len(lines) == 1, out
    assert "a.py:1" in lines[0] and "face_landmarker.task" in lines[0]


def test_gate_check_shows_the_line_in_advisories(repo: Path) -> None:
    (repo / "a.py").write_text(_MEMO, encoding="utf-8")

    out = _commit(repo, gate_check=True)

    assert out["passed"] is True, out
    assert len(_scratch_lines(out["advisories"])) == 1, out


def test_two_files_give_one_line() -> None:
    outcome = _gate({"a.py": _MEMO.encode(), "b.py": _MEMO.encode()})

    assert outcome.passed is True
    assert len(outcome.diagnostics) == 1
    assert outcome.diagnostics[0].endswith("(+1 more)")


@pytest.mark.parametrize(
    "files",
    [
        {"gone.py": None},
        {"a.py": b'open("scratch/warp/run/a.json").read()\n'},
        {"a.py": _SELF_MADE.encode()},
        {"a.md": _MEMO.encode()},
    ],
    ids=["deleted", "engine-warp", "self-made", "unscanned-type"],
)
def test_quiet_cases(files: dict) -> None:
    outcome = _gate(files)
    assert outcome.passed is True and outcome.diagnostics == []


def test_an_unscanned_file_is_never_read() -> None:
    def reader(rel: str) -> None:
        raise AssertionError(rel)

    outcome = commit_gates.scratch_input_advisory_gate("/repo", ["a.md", "b.bin"], reader)
    assert outcome.passed is True and outcome.skipped is True


def test_a_raising_detector_still_lands(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs) -> None:
        raise RuntimeError("detector fault")

    monkeypatch.setattr(scratch_reads, "scratch_reads", boom)
    (repo / "a.py").write_text(_MEMO, encoding="utf-8")
    before = _git(repo, "rev-parse", "HEAD")

    out = _commit(repo)

    assert _git(repo, "rev-parse", "HEAD") != before, out
    assert _scratch_lines(out.get("warnings")) == []


def test_the_gate_adds_no_spawn(repo: Path) -> None:
    (repo / "a.py").write_text(_MEMO, encoding="utf-8")

    out = _commit(repo, gate_check=True)

    rows = [row for row in out["gates"] if "scratch_input_advisory_gate" in row.values()]
    assert len(rows) == 1, out["gates"]
    assert rows[0]["spawns"] == 0, rows


def test_the_scratch_line_is_not_recorded_as_a_reparse_advisory(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list = []
    monkeypatch.setattr(commit_v2, "_record_reparse_advisories", lambda lines, root: recorded.extend(lines))
    (repo / "a.py").write_text(_MEMO, encoding="utf-8")

    out = _commit(repo)

    assert len(_scratch_lines(out.get("warnings"))) == 1, out
    assert recorded == []


@pytest.mark.parametrize("text, expected", [(_MEMO, 1), (_SELF_MADE, 0)], ids=["needed", "self-made"])
def test_hand_land_carries_one_line_and_still_commits(repo: Path, text: str, expected: int) -> None:
    (repo / "a.py").write_text(text, encoding="utf-8")
    (repo / "b.py").write_text(text, encoding="utf-8")
    before = _git(repo, "rev-parse", "HEAD")

    out = hand_land.hand_land({"repo_root": str(repo), "paths": ["a.py", "b.py"], "message": "land"})

    assert out["ok"] is True, out
    assert _git(repo, "rev-parse", "HEAD") == out["sha"] != before
    assert len(_scratch_lines(out.get("scratch_input_advisory"))) == expected, out


@pytest.mark.parametrize("text, expected", [(_MEMO, 1), (_SELF_MADE, 0)], ids=["needed", "self-made"])
def test_safe_commit_offer_carries_one_line_and_still_commits(repo: Path, text: str, expected: int) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(".coordinator-local/\n", encoding="utf-8")
    core.init("mine", cwd=str(repo))
    for name in ("a.py", "b.py"):
        (repo / name).write_text(text, encoding="utf-8")
        scope.touch("mine", name, cwd=str(repo))
    before = _git(repo, "rev-parse", "HEAD")

    out = safe_commit_offer._handler(
        {"session_id": "mine", "cwd": str(repo), "message": "add", "on_main_reason": "test fixture"}
    )

    assert _git(repo, "rev-parse", "HEAD") != before, out
    assert sorted(out["outcome"]["committed_paths"]) == ["a.py", "b.py"], out
    assert len(_scratch_lines(out.get("scratch_input_advisory"))) == expected, out
    assert out["rendered"].count("[scratch-input]") == expected, out["rendered"]
