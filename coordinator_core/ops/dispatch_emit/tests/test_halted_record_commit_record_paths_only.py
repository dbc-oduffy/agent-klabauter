"""A halt-record commit stages record paths only, by explicit pathspec; a claimed non-record path is refused by name."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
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
from coordinator_core.session import scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"
OWN_PRODUCT = ("product.py", "extra.py", "docs/guide.md")


def _claim(monkeypatch, paths) -> None:
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: list(paths))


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


def test_a_claimed_record_path_still_lands(repo, monkeypatch):
    _write_record(repo, RUN)
    (repo / "docs" / "delivery").mkdir(parents=True)
    (repo / "docs" / "delivery" / "note.md").write_text("n\n", encoding="utf-8")
    _claim(monkeypatch, ["docs/delivery/note.md"])

    out = _call(repo, session_id=SESSION, doc_paths=["docs/delivery/note.md"])

    assert out["committed"] is True, out
    assert "docs/delivery/note.md" in set(_landed(repo, out, "--name-only"))
