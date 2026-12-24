"""research.close rewrites relative Markdown links to archived locations and flags unresolved ones."""

from __future__ import annotations

import asyncio
import datetime
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.research_close import _handler
from coordinator_core.testing import git_setup
from coordinator_core.session import claim_index

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture(autouse=True)
def claims(tmp_path: Path, monkeypatch) -> Path:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    real = claim_index.commit_set
    monkeypatch.setattr(
        claim_index, "commit_set",
        lambda sid, sessions_dir=None, cwd=None: real(sid, sessions_dir=str(sessions), cwd=cwd),
    )
    return sessions


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _scratch(tmp_path: Path, synthesis: str) -> Path:
    s = tmp_path / "scratch"
    s.mkdir()
    (s / "synthesis.md").write_text(synthesis, encoding="utf-8")
    (s / "A-assessment.md").write_text("# A\n\nsee [B](B-assessment.md)\n", encoding="utf-8")
    (s / "B-assessment.md").write_text("# B\n", encoding="utf-8")
    return s


def _close(repo: Path, scratch: Path) -> dict:
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md", "A-assessment.md", "B-assessment.md"],
    }
    return asyncio.run(_handler(params, repo / ".git"))


def _run_dir(repo: Path) -> Path:
    return repo / "docs" / "research" / "topic" / f"{datetime.date.today().isoformat()}-topic"


def _unresolved(archive: Path) -> list[tuple[str, str]]:
    bad = []
    for md in archive.rglob("*.md"):
        for target in _LINK_RE.findall(md.read_text(encoding="utf-8")):
            if re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*:|#|/)", target):
                continue
            if not (md.parent / target.split("#")[0]).exists():
                bad.append((md.name, target))
    return bad


def test_sibling_links_follow_the_archive_relocation_and_resolve(repo, tmp_path):
    scratch = _scratch(tmp_path, "[A](A-assessment.md) and [B](./B-assessment.md#top)\n")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert "broken_links" not in out
    run = _run_dir(repo)
    syn = (run / "synthesis.md").read_text(encoding="utf-8")
    assert "[A](outputs/A-assessment.md)" in syn and "[B](outputs/B-assessment.md#top)" in syn
    assert "see [B](B-assessment.md)" in (run / "outputs" / "A-assessment.md").read_text(encoding="utf-8")
    assert _unresolved(run) == []
    assert _git(repo, "status", "--porcelain") == ""


def test_a_dangling_link_is_a_flag_not_a_refusal(repo, tmp_path):
    scratch = _scratch(tmp_path, "[A](A-assessment.md) [gone](missing.md)\n")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["committed"] is True and out["deliverable"] is True, out
    assert out["broken_links"] == [{"file": "synthesis.md", "link": "missing.md"}]
    assert "[gone](missing.md)" in (_run_dir(repo) / "synthesis.md").read_text(encoding="utf-8")


def test_external_anchor_absolute_and_fenced_links_are_untouched(repo, tmp_path):
    body = (
        "[w](https://example.com/A-assessment.md) [m](mailto:a@b.c) [h](#head) [abs](/A-assessment.md)\n"
        "```\n[code](B-assessment.md)\n```\n"
    )
    out = _close(repo, _scratch(tmp_path, body))
    assert out["exit_code"] == 0, out
    assert (_run_dir(repo) / "synthesis.md").read_text(encoding="utf-8") == body
    assert "broken_links" not in out


def test_a_second_close_is_a_noop_with_the_rewritten_bytes(repo, tmp_path):
    scratch = _scratch(tmp_path, "[A](A-assessment.md)\n")
    first = _close(repo, scratch)
    second = _close(repo, scratch)
    assert second["exit_code"] == 0 and second["sha"] == first["sha"], second


def test_a_link_to_a_repo_file_outside_the_run_follows_the_archive_depth(repo):
    scratch = repo / ".coordinator-local" / "run"
    scratch.parent.mkdir()
    scratch = _scratch(scratch.parent, "[seed](../../seed.txt#L1)\n")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0, out
    assert "broken_links" not in out
    assert "[seed](../../../../seed.txt#L1)" in (_run_dir(repo) / "synthesis.md").read_text(encoding="utf-8")
    assert _unresolved(_run_dir(repo)) == []
