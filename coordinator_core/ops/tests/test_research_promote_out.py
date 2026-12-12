"""research.promote_out: the only writer into permanent_root, reviewed and provenance-stamped."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.research_promote_out import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_RUN_DIR = "docs/research/topic/2026-12-01-topic"
_TARGET = "docs/reference/research/topic/2026-12-01-topic"
_RECEIPT = "docs/review/receipt.md"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _declare(repo: Path, permanent_root: str | None = "docs/reference/research", **per_audience) -> None:
    data = {"working_root": "docs/research"}
    if permanent_root is not None:
        data["permanent_root"] = {"client": permanent_root, "internal": permanent_root}
    if per_audience:
        data["permanent_root"] = per_audience
    _write(repo, ".coordinator/research-roots.json", json.dumps(data))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    _declare(r)
    _write(r, f"{_RUN_DIR}/trail.yaml", 'run_id: "r1"\nsizing: null\nvalue_class: "tier"\ntier: "corpus"\n'
           'destination: "repo"\naudience: "internal"\npermanence: "working"\noutput_count: 2\npaths: []\n')
    _write(r, f"{_RUN_DIR}/synthesis.md", "synthesis body\n")
    _write(r, f"{_RUN_DIR}/outputs/seg/extra.md", "extra body\n")
    _write(r, f"{_RUN_DIR}/workdir/scratch.md", "never promoted\n")
    _write(r, _RECEIPT, "---\nreview_receipt:\n  run_id: r1\n  session_id: s1\n  agent_type: reviewer\n"
           "review_completion:\n  stamped_at: now\n---\nreviewed\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _promote(repo: Path, **params) -> dict:
    base = {"run_id": "r1", "review_ref": _RECEIPT}
    base.update({k: v for k, v in params.items() if v is not None})
    for k, v in params.items():
        if v is None:
            base.pop(k, None)
    return asyncio.run(_handler(base, repo / ".git"))


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def test_promote_copies_synthesis_and_outputs_and_records_provenance(repo):
    head = _head(repo)
    out = _promote(repo)
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert (repo / _TARGET / "synthesis.md").read_text() == "synthesis body\n"
    assert (repo / _TARGET / "outputs/seg/extra.md").read_text() == "extra body\n"
    assert not (repo / _TARGET / "workdir").exists()
    prov = (repo / _TARGET / "provenance.yaml").read_text().splitlines()
    assert 'source_run_id: "r1"' in prov
    assert f'source_sha: "{head}"' in prov
    assert f'source_trail: "{_RUN_DIR}/trail.yaml"' in prov
    assert f'review_ref: "{_RECEIPT}"' in prov
    assert any(line.startswith("promoted_at: ") for line in prov)
    assert out["source_sha"] == head and _head(repo) == out["sha"] != head
    assert _git(repo, "status", "--porcelain", "--", "docs/reference") == ""


def test_promote_without_review_ref_refuses_naming_review_ref(repo):
    head = _head(repo)
    out = _promote(repo, review_ref=None)
    assert out["exit_code"] == 1 and "review_ref" in out["error"]
    assert not (repo / "docs/reference").exists() and _head(repo) == head


def test_promote_refuses_an_untracked_or_unreceipted_review_ref(repo):
    _write(repo, "docs/review/untracked.md", "---\nreview_receipt: {}\nreview_completion: {}\n---\n")
    _write(repo, "docs/review/plain.md", "no frontmatter\n")
    _write(repo, "docs/review/blank.md", "---\nreview_receipt:\n  session_id: s1\n---\n")
    _git(repo, "add", "docs/review/plain.md", "docs/review/blank.md")
    _git(repo, "commit", "-q", "-m", "more")
    for ref in ("docs/review/untracked.md", "docs/review/plain.md", "docs/review/blank.md", "../escape.md"):
        out = _promote(repo, review_ref=ref)
        assert out["exit_code"] == 1 and "review_ref" in out["error"], (ref, out)
    assert not (repo / "docs/reference").exists()


def test_a_receipt_naming_another_run_or_no_run_is_refused(repo):
    _write(repo, "docs/review/other.md", "---\nreview_receipt:\n  run_id: r9\n  verdict: yes\n---\n")
    _write(repo, "docs/review/norun.md", "---\nreview_receipt:\n  verdict: yes\n---\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "other")
    for ref in ("docs/review/other.md", "docs/review/norun.md"):
        out = _promote(repo, review_ref=ref)
        assert out["exit_code"] == 1 and "run_id" in out["error"], (ref, out)
    assert not (repo / "docs/reference").exists()


def test_a_dashed_line_inside_frontmatter_does_not_close_it(repo):
    _write(repo, "docs/review/dash.md",
           "---\nreview_receipt:\n  run_id: r1\n  note: x\n----\n  verdict: yes\n---\nbody\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "dash")
    assert _promote(repo, review_ref="docs/review/dash.md")["exit_code"] == 1


def test_a_receipt_with_verdict_yes_and_no_completion_is_accepted(repo):
    _write(repo, "docs/review/yes.md", "---\nreview_receipt:\n  run_id: r1\n  verdict: yes\n---\n")
    _git(repo, "add", "docs/review/yes.md")
    _git(repo, "commit", "-q", "-m", "yes")
    assert _promote(repo, review_ref="docs/review/yes.md")["exit_code"] == 0


@pytest.mark.parametrize("declared", [None, "missing"])
def test_promote_refuses_when_permanent_root_is_undeclared(repo, declared):
    if declared is None:
        _declare(repo, permanent_root=None)
    else:
        (repo / ".coordinator/research-roots.json").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "roots")
    head = _head(repo)
    out = _promote(repo)
    assert out["exit_code"] == 1 and ".coordinator/research-roots.json:permanent_root" in out["error"]
    assert _head(repo) == head and not (repo / "docs/reference").exists()


def test_promote_refuses_an_unknown_run(repo):
    out = _promote(repo, run_id="nope")
    assert out["exit_code"] == 1 and "nope" in out["error"]


def test_promote_refuses_a_local_only_trail(repo):
    p = repo / _RUN_DIR / "trail.yaml"
    p.write_text(p.read_text().replace('destination: "repo"', 'destination: "local-only"'))
    out = _promote(repo)
    assert out["exit_code"] == 1 and "local-only" in out["error"]


def test_promote_refuses_an_untracked_source_file(repo):
    _write(repo, f"{_RUN_DIR}/outputs/new.md", "fresh\n")
    out = _promote(repo)
    assert out["exit_code"] == 1 and "untracked" in out["error"] and "outputs/new.md" in out["error"]
    assert not (repo / "docs/reference").exists()


def test_promote_refuses_a_source_file_that_differs_from_head(repo):
    _write(repo, f"{_RUN_DIR}/synthesis.md", "edited after the commit\n")
    out = _promote(repo)
    assert out["exit_code"] == 1 and "differs from HEAD" in out["error"] and "synthesis.md" in out["error"]
    assert not (repo / "docs/reference").exists()


def test_rerun_on_byte_equal_content_is_an_idempotent_noop(repo):
    first = _promote(repo)
    head = _head(repo)
    prov = (repo / _TARGET / "provenance.yaml").read_bytes()
    second = _promote(repo)
    assert second["exit_code"] == 0 and second["already_promoted"] is True and second["committed"] is False
    assert _head(repo) == head == first["sha"]
    assert (repo / _TARGET / "provenance.yaml").read_bytes() == prov


def test_a_target_file_with_different_bytes_is_refused_never_overwritten(repo):
    _write(repo, f"{_TARGET}/synthesis.md", "someone else's bytes\n")
    out = _promote(repo)
    assert out["exit_code"] == 1 and "refusing to overwrite" in out["error"]
    assert (repo / _TARGET / "synthesis.md").read_text() == "someone else's bytes\n"
    assert not (repo / _TARGET / "provenance.yaml").exists()


def test_a_target_run_dir_promoted_from_another_run_is_refused(repo):
    _promote(repo)
    p = repo / _RUN_DIR / "trail.yaml"
    p.write_text(p.read_text().replace('run_id: "r1"', 'run_id: "r2"'))
    _write(repo, "docs/review/r2.md", "---\nreview_receipt:\n  run_id: r2\n  verdict: yes\n---\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "r2")
    out = _promote(repo, run_id="r2", review_ref="docs/review/r2.md")
    assert out["exit_code"] == 1 and "another run" in out["error"]


def _refuse_commit(monkeypatch):
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops import research_promote_out as mod

    def boom(*_a, **_k):
        raise CommitRefused("pinned refusal")

    monkeypatch.setattr(mod, "commit_paths", boom)


def test_a_refused_commit_removes_every_file_it_created(repo, monkeypatch):
    head = _head(repo)
    _refuse_commit(monkeypatch)
    out = _promote(repo)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    assert not (repo / _TARGET / "synthesis.md").exists()
    assert not (repo / _TARGET / "outputs/seg/extra.md").exists()
    assert not (repo / _TARGET / "provenance.yaml").exists()
    assert _head(repo) == head


def test_a_refused_commit_keeps_a_provenance_file_that_pre_existed(repo, monkeypatch):
    first = _promote(repo)
    assert first["exit_code"] == 0
    (repo / _TARGET / "synthesis.md").unlink()
    _git(repo, "rm", "-q", "--cached", f"{_TARGET}/synthesis.md")
    _git(repo, "commit", "-q", "-m", "drop synthesis")
    _refuse_commit(monkeypatch)
    out = _promote(repo)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    kept = (repo / _TARGET / "provenance.yaml").read_text().splitlines()
    assert 'source_run_id: "r1"' in kept
    assert not (repo / _TARGET / "synthesis.md").exists()


def test_nothing_to_commit_reports_not_committed(repo, monkeypatch):
    from coordinator_core.git.commit import NothingToCommit
    from coordinator_core.ops import research_promote_out as mod

    def empty(*_a, **_k):
        raise NothingToCommit("pinned")

    monkeypatch.setattr(mod, "commit_paths", empty)
    out = _promote(repo)
    assert out["exit_code"] == 0 and out["committed"] is False, out
    assert out["sha"] == _head(repo)


def _set_trail_audience(repo: Path, audience: str | None) -> None:
    p = repo / _RUN_DIR / "trail.yaml"
    text = p.read_text().replace('audience: "internal"\n', "")
    if audience is not None:
        text = text.replace('destination: "repo"\n', f'destination: "repo"\naudience: "{audience}"\n')
    p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "audience")


def test_the_trail_audience_picks_its_own_permanent_root(repo):
    _declare(repo, client="corpus/research", internal="docs/internal-ref")
    _set_trail_audience(repo, "client")
    out = _promote(repo)
    assert out["exit_code"] == 0 and out["target"] == "corpus/research/topic/2026-12-01-topic", out
    assert (repo / out["target"] / "synthesis.md").is_file()
    assert not (repo / "docs/internal-ref").exists()


def test_an_undeclared_audience_root_is_refused_naming_the_key_before_any_write(repo):
    _declare(repo, internal="docs/internal-ref")
    _set_trail_audience(repo, "client")
    head = _head(repo)
    out = _promote(repo)
    assert out["exit_code"] == 1 and "permanent_root.client" in out["error"], out
    assert _head(repo) == head and not (repo / "docs/internal-ref").exists()


def test_a_trail_with_no_audience_is_refused(repo):
    _set_trail_audience(repo, None)
    head = _head(repo)
    out = _promote(repo)
    assert out["exit_code"] == 1 and "audience" in out["error"], out
    assert _head(repo) == head and not (repo / "docs/reference").exists()


def test_a_legacy_string_permanent_root_is_refused(repo):
    _write(repo, ".coordinator/research-roots.json",
           json.dumps({"working_root": "docs/research", "permanent_root": "docs/reference/research"}))
    out = _promote(repo)
    assert out["exit_code"] == 1 and "permanent_root" in out["error"] and "{client, internal}" in out["error"]
    assert not (repo / "docs/reference").exists()


def test_a_permanent_root_equal_to_the_working_root_writes_provenance_in_place(repo):
    _declare(repo, internal="docs/research")
    out = _promote(repo)
    assert out["exit_code"] == 0 and out["committed"] is True and out["target"] == _RUN_DIR, out
    prov = (repo / _RUN_DIR / "provenance.yaml").read_text().splitlines()
    assert 'source_run_id: "r1"' in prov
    assert (repo / _RUN_DIR / "synthesis.md").read_text() == "synthesis body\n"
    assert _git(repo, "status", "--porcelain", "--", "docs/research") == ""


def test_promote_landed_records_the_review_ref_without_a_receipt(repo):
    from coordinator_core.ops.research_promote_out import promote_landed

    head = _head(repo)
    out = promote_landed(repo, "r1", "research.close", "")
    assert out["exit_code"] == 0 and out["committed"] is True and out["source_sha"] == head, out
    assert 'review_ref: "research.close"' in (repo / _TARGET / "provenance.yaml").read_text().splitlines()
    refused = _promote(repo, run_id="r1", review_ref="research.close")
    assert refused["exit_code"] == 1 and "review_ref" in refused["error"], refused
