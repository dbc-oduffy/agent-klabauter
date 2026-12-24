"""research.close promotes a permanent run into its audience's permanent root."""

from __future__ import annotations

import asyncio
import datetime
import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.research_close import _handler
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SIZING = "state/sizings/x.yaml"
_ROOTS = {"client": "corpus/research", "internal": "docs/reference/research"}


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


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


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    s = tmp_path / "scratch"
    s.mkdir()
    (s / "final.md").write_bytes(b"final body\n")
    return s


def _declare(repo: Path, permanent_root: object = _ROOTS, working_root: str = "docs/research") -> None:
    p = repo / ".coordinator" / "research-roots.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"working_root": working_root, "permanent_root": permanent_root}), encoding="utf-8")
    _git(repo, "add", ".coordinator/research-roots.json")
    _git(repo, "commit", "-q", "-m", "roots")


def _sizing(repo: Path, permanence: str | None, audience: str | None) -> bytes:
    p = repo / _SIZING
    p.parent.mkdir(parents=True, exist_ok=True)
    block = "research:\n  question: q\n"
    block += f"  permanence: {permanence}\n" if permanence else ""
    block += f"  audience: {audience}\n" if audience else ""
    p.write_text("size: S\n" + block, encoding="utf-8")
    return p.read_bytes()


def _close(repo: Path, scratch: Path, **extra) -> dict:
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["final.md"], "sizing": _SIZING,
    }
    params.update(extra)
    return asyncio.run(_handler(params, repo / ".git"))


def _run_dir() -> str:
    return f"docs/research/topic/{datetime.date.today().isoformat()}-topic"


def _count(repo: Path) -> int:
    return int(_git(repo, "rev-list", "--count", "HEAD"))


@pytest.mark.parametrize("audience", ["client", "internal"])
def test_a_permanent_run_lands_under_its_own_audience_root_with_provenance(repo, scratch, audience):
    _declare(repo)
    _sizing(repo, "permanent", audience)
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["committed"] is True, out
    target = f"{_ROOTS[audience]}/topic/{datetime.date.today().isoformat()}-topic"
    assert out["promoted"]["target"] == target
    other = _ROOTS["internal" if audience == "client" else "client"]
    assert (repo / target / "outputs" / "final.md").read_text() == "final body\n"
    assert not (repo / other).exists()
    prov = (repo / target / "provenance.yaml").read_text(encoding="utf-8")
    assert 'source_run_id: "r1"' in prov
    assert f'source_sha: "{out["promoted"]["source_sha"]}"' in prov
    assert out["promoted"]["source_sha"] == out["sha"]
    assert 'review_ref: "research.close"' in prov
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "ls-files", f"{target}/provenance.yaml") == f"{target}/provenance.yaml"


def test_a_working_run_promotes_nothing(repo, scratch):
    _declare(repo)
    _sizing(repo, "working", "client")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and "promoted" not in out, out
    assert not (repo / "corpus").exists()
    assert not (repo / _run_dir() / "provenance.yaml").exists()


@pytest.mark.parametrize("audience", ["client", "internal"])
def test_an_undeclared_audience_root_refuses_before_any_write(repo, scratch, audience):
    declared = {a: r for a, r in _ROOTS.items() if a != audience}
    _declare(repo, declared)
    before = _sizing(repo, "permanent", audience)
    _git(repo, "add", _SIZING)
    _git(repo, "commit", "-q", "-m", "sizing")
    head = _git(repo, "rev-parse", "HEAD")
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and out["committed"] is False, out
    assert "research roots refused" in out["error"] and f"permanent_root.{audience}" in out["error"]
    assert (repo / _SIZING).read_bytes() == before
    assert _git(repo, "rev-parse", "HEAD") == head and not (repo / "docs").exists()
    assert _git(repo, "status", "--porcelain") == ""


def test_a_repo_with_no_roots_file_refuses_a_permanent_run(repo, scratch):
    before = _sizing(repo, "permanent", "internal")
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "permanent_root.internal" in out["error"], out
    assert (repo / _SIZING).read_bytes() == before and not (repo / "docs").exists()


@pytest.mark.parametrize("audience", ["client", "internal"])
def test_a_string_permanent_root_serves_every_audience(repo, scratch, audience):
    _declare(repo, "docs/reference/research")
    _sizing(repo, "permanent", audience)
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["committed"] is True, out
    target = f"docs/reference/research/topic/{datetime.date.today().isoformat()}-topic"
    assert out["promoted"]["target"] == target
    assert (repo / target / "outputs" / "final.md").read_text() == "final body\n"


def test_a_permanent_run_with_no_audience_refuses_before_any_write(repo, scratch):
    _declare(repo)
    before = _sizing(repo, "permanent", None)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "audience" in out["error"], out
    assert (repo / _SIZING).read_bytes() == before and not (repo / "docs").exists()


def test_a_permanent_local_only_run_refuses(repo, scratch, tmp_path):
    _declare(repo)
    before = _sizing(repo, "permanent", "client")
    out = _close(repo, scratch, local_root=str(tmp_path / "outside"))
    assert out["exit_code"] == 1 and "local-only" in out["error"], out
    assert (repo / _SIZING).read_bytes() == before and not (repo / "docs").exists()


def test_a_permanent_root_equal_to_the_working_root_writes_provenance_in_place(repo, scratch):
    _declare(repo, {"client": "docs/research", "internal": "docs/research"})
    _sizing(repo, "permanent", "internal")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0, out
    assert out["promoted"]["target"] == _run_dir()
    assert 'source_run_id: "r1"' in (repo / _run_dir() / "provenance.yaml").read_text(encoding="utf-8")
    assert _git(repo, "status", "--porcelain") == ""


def test_a_promotion_failure_keeps_the_close_commit_and_a_rerun_promotes_without_recommitting(repo, scratch):
    _declare(repo)
    _sizing(repo, "permanent", "client")
    target = f"{_ROOTS['client']}/topic/{datetime.date.today().isoformat()}-topic"
    blocker = repo / target / "outputs" / "final.md"
    blocker.parent.mkdir(parents=True)
    blocker.write_bytes(b"different\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "conflicting file")
    failed = _close(repo, scratch)
    assert failed["exit_code"] == 1 and failed["ok"] is False, failed
    assert "different content" in failed["promote_error"]
    close_sha = failed["committed_close"]
    assert close_sha and _git(repo, "rev-parse", "HEAD") == close_sha
    assert failed["committed"] is True and failed["sha"] == close_sha and failed["exit_code"] == 1
    assert not (repo / target / "provenance.yaml").exists()
    _git(repo, "rm", "-q", f"{target}/outputs/final.md")
    _git(repo, "commit", "-q", "-m", "clear the conflict")
    n = _count(repo)
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["promoted"]["target"] == target, out
    assert out["sha"] == close_sha
    assert _count(repo) == n + 1
    assert (repo / target / "provenance.yaml").is_file()


def test_a_reclose_of_a_promoted_run_is_idempotent(repo, scratch):
    _declare(repo)
    _sizing(repo, "permanent", "internal")
    first = _close(repo, scratch)
    n = _count(repo)
    second = _close(repo, scratch)
    assert first["exit_code"] == 0 and second["exit_code"] == 0, second
    assert second["sha"] == first["sha"] and _count(repo) == n
    assert second["promoted"]["target"] == first["promoted"]["target"]


def test_the_permanent_close_path_is_two_commits_and_measured(repo, scratch):
    _declare(repo)
    _sizing(repo, "permanent", "client")
    _git(repo, "add", _SIZING)
    _git(repo, "commit", "-q", "-m", "sizing")
    n = _count(repo)
    start = time.perf_counter()
    out = _close(repo, scratch)
    elapsed = time.perf_counter() - start
    assert out["exit_code"] == 0, out.get("error")
    assert _count(repo) == n + 2
    print(f"permanent close elapsed_ms={elapsed * 1000:.0f}")
