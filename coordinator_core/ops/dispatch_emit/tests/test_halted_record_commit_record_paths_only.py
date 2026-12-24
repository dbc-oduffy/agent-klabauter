"""A halt-record commit stages record paths only, by explicit pathspec; a claimed non-record path is refused by name."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit.ask_contract import delivery_note_rel
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _dirty_elsewhere,
    _git,
    _landed,
    _status,
    _write_record,
    repo,
)
from coordinator_core.ops.state_commit_policy import CROSS_BOX_RECORD_FILES
from coordinator_core.session import scope
from coordinator_core.session.record_homes import home_rel

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"
OWN_PRODUCT = ("product.py", "extra.py", "docs/guide.md")
REPO_ROOT = Path(__file__).resolve().parents[4]


def _claim(monkeypatch, paths) -> None:
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: list(paths))


def _ignored(root: Path, rel: str) -> bool:
    """True when git check-ignore reports `rel` ignored (exit 0); exit 1 is the truthful 'not ignored'."""
    return subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=str(root), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0


def test_a_halted_run_with_claimed_own_product_paths_and_a_foreign_hunk_commits_record_paths_only(repo, monkeypatch):
    _write_record(repo, RUN)
    _dirty_elsewhere(repo)
    (repo / "extra.py").write_text("y = 1\n", encoding="utf-8")
    foreign = (repo / "product.py").read_text(encoding="utf-8") + "z = 3  # foreign hunk\n"
    (repo / "product.py").write_text(foreign, encoding="utf-8")
    _claim(monkeypatch, OWN_PRODUCT)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _call(repo, session_id=SESSION, doc_paths=list(OWN_PRODUCT))

    assert out["committed"] is True, out
    names = set(_landed(repo, out, "--name-only"))
    assert names and all(hrc.is_halt_record_path(n) for n in names), names
    assert outcome_rel(RUN) in names
    assert out["withheld"]["extra.py"] == hrc.HALT_PRODUCT_REASON, out["withheld"]
    for path in OWN_PRODUCT:
        assert path in out["withheld"], (path, out["withheld"])
        assert path not in out["run_artifacts"]["landed"]
    assert _git(["rev-parse", "HEAD~1"], repo).strip() == head
    assert (repo / "product.py").read_text(encoding="utf-8") == foreign
    assert (repo / "extra.py").read_text(encoding="utf-8") == "y = 1\n"
    status = _status(repo)
    assert {"product.py", "extra.py", "docs/guide.md"} <= set(status)
    assert _git(["diff", "--cached", "--name-only"], repo) == ""


def test_a_claimed_product_test_without_its_source_in_the_commit_stays_in_the_worktree(repo, monkeypatch):
    _write_record(repo, RUN)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_product.py").write_text("from product import x\n\n\ndef test_x():\n    assert x\n", encoding="utf-8")
    _claim(monkeypatch, ["tests/test_product.py"])

    out = _call(repo, session_id=SESSION, doc_paths=["tests/test_product.py"])

    assert out["committed"] is True, out
    assert "tests/test_product.py" not in set(_landed(repo, out, "--name-only"))
    assert out["withheld"]["tests/test_product.py"] == hrc.HALT_PRODUCT_REASON, out["withheld"]
    assert (repo / "tests" / "test_product.py").exists()
    assert _git(["diff", "--cached", "--name-only"], repo) == ""


def test_a_claimed_record_path_still_lands(repo, monkeypatch):
    _write_record(repo, RUN)
    own = delivery_note_rel(RUN)
    (repo / own).parent.mkdir(parents=True, exist_ok=True)
    (repo / own).write_text("n\n", encoding="utf-8")
    _claim(monkeypatch, [own])

    out = _call(repo, session_id=SESSION, doc_paths=[own])

    assert out["committed"] is True, out
    assert own in set(_landed(repo, out, "--name-only"))


def test_a_claimed_docs_path_that_is_not_this_runs_record_is_withheld(repo, monkeypatch):
    _write_record(repo, RUN)
    own = delivery_note_rel(RUN)
    other = delivery_note_rel("ask-20261015T000000-bbbbbb")
    for rel in (own, other, "docs/delivery/note.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("n\n", encoding="utf-8")
    _claim(monkeypatch, [own, other, "docs/delivery/note.md"])

    out = _call(repo, session_id=SESSION, doc_paths=[own, other, "docs/delivery/note.md"])

    assert out["committed"] is True, out
    names = set(_landed(repo, out, "--name-only"))
    assert own in names
    for rel in (other, "docs/delivery/note.md"):
        assert rel not in names, names
        assert out["withheld"][rel] == hrc.HALT_PRODUCT_REASON, out["withheld"]
        assert (repo / rel).exists()


def test_the_repo_ignore_rule_admits_exactly_the_allowlisted_run_files(repo):
    shipped = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    (repo / ".gitignore").write_text(shipped, encoding="utf-8")
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    run_dir = f"{home_rel('warp')}/{RUN}"
    for name in sorted(CROSS_BOX_RECORD_FILES):
        assert not _ignored(repo, f"{run_dir}/{name}"), name
    for name in ("run.json", "requirements.md", "halted.json"):
        assert not _ignored(repo, f"{run_dir}/{name}"), name
    for name in ("run-stage.json", "landed.json", "evicted.json", "withheld-blobs/5d17713d"):
        assert _ignored(repo, f"{run_dir}/{name}"), name
    assert _ignored(repo, f"{run_dir}/nested/halted.json")


def test_every_path_a_halt_commit_stages_is_not_ignored_by_the_shipped_rule(repo):
    (repo / ".gitignore").write_text((REPO_ROOT / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8")
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    _git(["add", ".gitignore"], repo)
    _git(["commit", "-q", "-m", "ignore rule"], repo)
    _write_record(repo, RUN, ("ask.md", "pm-intent.md", "run.json", "manifest.json", "requirements.md", "run-stage.json"))

    out = _call(repo, **{hrc.HALTED_RECORD_PARAM: {"halted": "ledger-check", "detail": "row R1 open"}})

    assert out["committed"] is True, out
    names = [n for n in _landed(repo, out, "--name-only") if n]
    assert names
    assert [n for n in names if _ignored(repo, n)] == []
    run_dir = f"{home_rel('warp')}/{RUN}"
    assert f"{run_dir}/manifest.json" in names, names
    assert not any(n.startswith(run_dir + "/") and n.rsplit("/", 1)[-1] not in CROSS_BOX_RECORD_FILES for n in names), names


def test_a_run_dir_path_outside_the_record_allowlist_is_not_a_record_path():
    run_dir = f"{home_rel('warp')}/{RUN}"
    for name in ("evicted.json", "withheld-blobs/5d17713dabc", "nested/halted.json", "run-stage.json", "halted-review.json", "landed.json"):
        assert not hrc.is_halt_record_path(f"{run_dir}/{name}"), name
    for name in ("halted.json", "manifest.json", "run.json", "ask.md"):
        assert hrc.is_halt_record_path(f"{run_dir}/{name}"), name


def test_a_claimed_evicted_json_and_withheld_blob_under_the_run_dir_stay_in_the_worktree(repo, monkeypatch):
    _write_record(repo, RUN)
    run_dir = repo / home_rel("warp") / RUN
    (run_dir / "evicted.json").write_text("{}\n", encoding="utf-8")
    (run_dir / "withheld-blobs").mkdir()
    (run_dir / "withheld-blobs" / "5d17713d").write_text("blob\n", encoding="utf-8")
    leaked = [f"{home_rel('warp')}/{RUN}/evicted.json", f"{home_rel('warp')}/{RUN}/withheld-blobs/5d17713d"]
    _claim(monkeypatch, leaked)

    out = _call(repo, session_id=SESSION, doc_paths=leaked)

    assert out["committed"] is True, out
    names = set(_landed(repo, out, "--name-only"))
    assert not set(leaked) & names, names
    for path in leaked:
        assert path not in out.get("run_artifacts", {}).get("landed", []), path
        assert (repo / path).exists()
    assert _git(["diff", "--cached", "--name-only"], repo) == ""
