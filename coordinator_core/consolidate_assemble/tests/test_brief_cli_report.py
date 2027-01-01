"""Default `brief` through the real launcher prints the readable report; --json keeps the decision object."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REPO_ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = REPO_ROOT / "coordinator" / "bin" / "consolidate-assemble.py"
OLD_DATE = "2020-01-01T00:00:00Z"


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", check=True,
        env={**os.environ, **(env or {})}, **no_console_creationflags(),
    ).stdout


def _launch(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    env.pop("COORDINATOR_OVERRIDE_BRANCH", None)
    return subprocess.run(
        [sys.executable, str(LAUNCHER), *argv], cwd=str(cwd), capture_output=True,
        text=True, encoding="utf-8", env=env, **no_console_creationflags(),
    )


def _blocks(report: str) -> dict[str, list[str]]:
    """`{point id: lines}` for each "## <id>" heading, up to the next "## " heading."""
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in report.splitlines():
        if line.startswith("## "):
            current = blocks.setdefault(line[3:].strip(), [])
        elif current is not None:
            current.append(line)
    return blocks


@pytest.fixture()
def stale_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    old = {"GIT_COMMITTER_DATE": OLD_DATE, "GIT_AUTHOR_DATE": OLD_DATE}
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@local")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "seed", env=old)
    for name in ("fix/stale-one", "feat/stale-two"):
        _git(repo, "checkout", "-q", "-b", name, "main")
        (repo / f"{name.replace('/', '_')}.txt").write_text(f"{name}\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"work on {name}", env=old)
    _git(repo, "checkout", "-q", "main")
    return repo


def test_default_brief_prints_report_with_a_verdict_per_point(stale_repo: Path) -> None:
    as_json = _launch(stale_repo, "brief", "--json")
    assert as_json.returncode == 0, as_json.stderr
    obj = json.loads(as_json.stdout)
    point_ids = [p["id"] for p in obj["judgment_points"]]
    assert any(pid.startswith("j-absorb-") for pid in point_ids), "fixture produced no absorb point"

    report = _launch(stale_repo, "brief")
    assert report.returncode == 0, report.stderr
    with pytest.raises(json.JSONDecodeError):
        json.loads(report.stdout)
    assert report.stdout.startswith("# consolidate-assemble brief")

    blocks = _blocks(report.stdout)
    for pid in point_ids:
        assert pid in blocks, f"no '## {pid}' block in the report"
        assert any(
            line.lstrip().startswith(("Recommend:", "Missing evidence:")) for line in blocks[pid]
        ), f"'## {pid}' holds no Recommend:/Missing evidence: line"


def test_summary_is_a_compact_json_line_smaller_than_json(stale_repo: Path) -> None:
    for name in ("fix/stale-three", "feat/stale-four"):
        _git(stale_repo, "checkout", "-q", "-b", name, "main")
        (stale_repo / f"{name.replace('/', '_')}.txt").write_text(f"{name}\n", encoding="utf-8", newline="\n")
        _git(stale_repo, "add", "-A")
        _git(stale_repo, "commit", "-q", "-m", f"work on {name}",
             env={"GIT_COMMITTER_DATE": OLD_DATE, "GIT_AUTHOR_DATE": OLD_DATE})
    _git(stale_repo, "checkout", "-q", "main")

    full = _launch(stale_repo, "brief", "--json")
    summary = _launch(stale_repo, "brief", "--summary")
    assert full.returncode == 0, full.stderr
    assert summary.returncode == 0, summary.stderr
    assert len(summary.stdout.strip().splitlines()) == 1
    full_obj = json.loads(full.stdout)
    obj = json.loads(summary.stdout)
    assert len(summary.stdout) < len(full.stdout)
    assert obj["counts"]["branches"] == len(full_obj["gates"]["branches"]) >= 5
    assert obj["counts"]["judgment_points"] == len(full_obj["judgment_points"])
    assert [p["id"] for p in obj["judgment_points"]] == [p["id"] for p in full_obj["judgment_points"]]
    assert "gates" not in obj and "evidence" not in summary.stdout
    assert obj["next_move"] == full_obj["next_move"]
    assert any(p["recommendation"] for p in obj["judgment_points"])


def test_summary_and_json_together_are_a_usage_error(stale_repo: Path) -> None:
    proc = _launch(stale_repo, "brief", "--json", "--summary")
    assert proc.returncode == 2
    assert "mutually exclusive" in proc.stderr


def test_usage_text_names_summary(stale_repo: Path) -> None:
    proc = _launch(stale_repo, "--help")
    assert "--summary" in proc.stdout


def test_apply_help_through_launcher_names_the_decisions_shape(stale_repo: Path) -> None:
    proc = _launch(stale_repo, "apply", "--help")
    assert proc.returncode == 0, proc.stderr
    assert "--decisions-file" in proc.stdout
    assert '{"disposition": "<value>"}' in proc.stdout
    assert "j-absorb-<branch>" in proc.stdout


def test_unknown_brief_flag_names_json_in_usage_error(stale_repo: Path) -> None:
    proc = _launch(stale_repo, "brief", "--bogus", "x")
    assert proc.returncode == 2
    assert "--json" in proc.stderr
