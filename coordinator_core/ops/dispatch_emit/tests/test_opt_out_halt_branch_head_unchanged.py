"""An onboarded repo that opts out through git config keeps its branch head unchanged by a halt."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import process_artifact_policy, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.foreign_repo, pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261015T000000-aaaaaa"
SELF = "5e1f0000-0000-4000-8000-0000000000b3"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    (root / "archive").mkdir()
    (root / "archive" / "keep.txt").write_text("k\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / "run.mjs").write_text("// script\n", encoding="utf-8")
    _git(["add", "run.mjs"], root)
    _git(["commit", "-q", "-m", "script"], root)
    return root


def _write_record(root: Path) -> None:
    rec = root / RECORD_DIR_ROOT / RUN
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "ask.md").write_text("ask\n", encoding="utf-8")
    (rec / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/x.yaml"}), encoding="utf-8")


def _halt(root: Path) -> dict:
    return terminal_commit._handler(
        {
            "script_path": "run.mjs", "run_id": RUN, "session_id": SELF,
            HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "r"},
        },
        repo_root=root / ".git",
    )


def test_opted_out_onboarded_repo_halt_leaves_head_unchanged_and_evidence_on_disk(repo):
    _git(["config", "coordinator.runArtifactCommits", "false"], repo)
    assert not process_artifact_policy.hosts_coordinator_state(repo)
    _write_record(repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _halt(repo)

    assert out.get("committed") is False, out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
    assert (repo / RECORD_DIR_ROOT / RUN / "ask.md").is_file()
    assert (repo / RECORD_DIR_ROOT / RUN / "run.json").is_file()
    assert out["withheld"], out
    assert set(out["withheld"].values()) == {process_artifact_policy.WITHHELD_REASON}
    assert (repo / RECORD_DIR_ROOT / RUN / "halted.json").is_file()
    assert _git(["status", "--porcelain", "-uall"], repo) == ""


def test_onboarded_repo_without_the_setting_still_commits_the_halt(repo):
    assert process_artifact_policy.hosts_coordinator_state(repo)
    _write_record(repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _halt(repo)

    assert out.get("committed") is True, out
    assert _git(["rev-parse", "HEAD"], repo).strip() != head
