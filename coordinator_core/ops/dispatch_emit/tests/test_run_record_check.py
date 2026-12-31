"""run_record_check: one run's records committed, nothing untracked, ignore block agreeing with the list."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_record_check
from coordinator_core.testing import git_setup
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_FILES

RUN = "warp-demo-20260101T000000-abc123"
RUN_DIR = f"state/warp/{RUN}"
RUN_JSON = f"{RUN_DIR}/run.json"
OUTCOME = f"state/run-evidence/{RUN}/outcome.json"
SIZING = "state/sizings/2026-01/demo.yaml"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _write(repo: Path, rel: str, text: str = "{}\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, *rels: str) -> None:
    _git(repo, "add", "--", *rels)
    _git(repo, "commit", "-q", "-m", "x")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for key, value in (
        ("user.email", "t@example.invalid"), ("user.name", "t"),
        ("core.autocrlf", "false"), ("core.excludesfile", str(tmp_path / "none")),
    ):
        _git(root, "config", key, value)
    names = sorted(CROSS_BOX_RECORD_FILES)
    block = ["state/warp/*", "!state/warp/*/", "state/warp/*/*", *(f"!state/warp/*/{n}" for n in names)]
    _write(root, ".gitignore", "\n".join(block) + "\n")
    _commit(root, ".gitignore")
    (root / RUN_DIR).mkdir(parents=True)
    return root


def _check(repo: Path, capsys, run: str = RUN) -> "tuple[int, dict]":
    code = run_record_check.main(["--repo", str(repo), "--run", run])
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    return code, json.loads(lines[0])


def test_untracked_run_json_fails_then_passes_once_committed(repo, capsys):
    _write(repo, RUN_JSON)
    _write(repo, f"{RUN_DIR}/prompts/p.md", "ignored scratch\n")
    code, out = _check(repo, capsys)
    assert code == 1
    assert out["untracked"] == [RUN_JSON]
    _commit(repo, RUN_JSON)
    assert _check(repo, capsys) == (
        0, {"run": RUN, "untracked": [], "uncommitted_records": [], "lists_agree": True}
    )


def test_edited_committed_record_is_uncommitted(repo, capsys):
    halted = f"{RUN_DIR}/halted.json"
    _write(repo, halted)
    _commit(repo, halted)
    _write(repo, halted, '{"edited": true}\n')
    code, out = _check(repo, capsys)
    assert (code, out["untracked"], out["uncommitted_records"]) == (1, [], [halted])


def test_outcome_and_sizing_outside_run_dir_are_checked(repo, capsys):
    _write(repo, RUN_JSON, json.dumps({"sizing_rel": SIZING}))
    _commit(repo, RUN_JSON)
    _write(repo, SIZING, "title: demo\n")
    _write(repo, OUTCOME)
    code, out = _check(repo, capsys)
    assert code == 1
    assert out["untracked"] == sorted([OUTCOME, SIZING])
    assert out["uncommitted_records"] == sorted([OUTCOME, SIZING])
    _commit(repo, SIZING, OUTCOME)
    assert _check(repo, capsys)[0] == 0


def test_ignored_kept_name_disagrees_and_is_uncommitted(repo, capsys):
    halted = f"{RUN_DIR}/halted.json"
    with (repo / ".gitignore").open("a", encoding="utf-8") as fh:
        fh.write("state/warp/*/halted.json\n")
    _write(repo, halted)
    code, out = _check(repo, capsys)
    assert (code, out["untracked"], out["uncommitted_records"], out["lists_agree"]) == (1, [], [halted], False)


def test_unignored_unlisted_name_disagrees(repo, capsys):
    with (repo / ".gitignore").open("a", encoding="utf-8") as fh:
        fh.write("!state/warp/*/prompts/\n!state/warp/*/prompts/a.md\n")
    code, out = _check(repo, capsys)
    assert (code, out["lists_agree"]) == (1, False)


@pytest.mark.parametrize("run", ["no-such-run", "..", f"{RUN}/prompts"])
def test_unknown_run_exits_2(repo, capsys, run):
    assert run_record_check.main(["--repo", str(repo), "--run", run]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err


def test_git_failure_exits_2(tmp_path, capsys):
    (tmp_path / RUN_DIR).mkdir(parents=True)
    assert run_record_check.main(["--repo", str(tmp_path), "--run", RUN]) == 2
    assert capsys.readouterr().out == ""


def test_runs_by_file_path_from_another_cwd(repo, tmp_path):
    _write(repo, RUN_JSON)
    proc = subprocess.run(
        [sys.executable, run_record_check.__file__, "--repo", str(repo), "--run", RUN],
        cwd=tmp_path, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 1, proc.stderr
    assert json.loads(proc.stdout)["untracked"] == [RUN_JSON]
