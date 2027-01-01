"""``claim_plan`` resolves a bare slug to docs/plans/ or docs/plans/YYYY-MM/."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.session import claims
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SLUG = "2026-12-03-dated-plan"
_PLAN = "---\nstatus: reviewed\ndeliverable_id: dlv-dated-plan-abc123\n---\n# plan\n"


def _git(repo, *args):
    return git_setup.run(
        ["git", *args], cwd=repo, capture_output=True, text=True,
        **no_console_creationflags(),
    )


def _repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(tmp_path, "add", "seed.txt")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _put(repo, rel):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_PLAN, encoding="utf-8")
    return p


@pytest.fixture
def me(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "me-sid")
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def test_resolver_flat_wins_then_single_dated_then_none(tmp_path):
    repo = _repo(tmp_path)
    assert claims._resolve_plan_rel(str(repo), _SLUG)[0] is None
    _put(repo, f"docs/plans/2026-12/{_SLUG}.md")
    assert claims._resolve_plan_rel(str(repo), _SLUG)[0] == f"docs/plans/2026-12/{_SLUG}.md"
    _put(repo, f"docs/plans/{_SLUG}.md")
    assert claims._resolve_plan_rel(str(repo), _SLUG)[0] == f"docs/plans/{_SLUG}.md"


def test_resolver_refuses_ambiguous_dated_matches_and_deep_nesting(tmp_path):
    repo = _repo(tmp_path)
    _put(repo, f"docs/plans/2026-11/{_SLUG}.md")
    _put(repo, f"docs/plans/2026-12/{_SLUG}.md")
    assert claims._resolve_plan_rel(str(repo), _SLUG)[0] is None
    other = "2026-12-03-deep"
    _put(repo, f"docs/plans/2026-12/sub/{other}.md")
    assert claims._resolve_plan_rel(str(repo), other)[0] is None


def test_for_execution_stamps_plan_in_dated_subdir(tmp_path, me):
    repo = _repo(tmp_path)
    rel = f"docs/plans/2026-12/{_SLUG}.md"
    _put(repo, rel)
    assert claims.claim_plan(_SLUG, cwd=str(repo), for_execution=True) is True
    assert "status: executing" in _git(repo, "show", f"HEAD:{rel}").stdout


def test_for_execution_flat_plan_still_resolves(tmp_path, me):
    repo = _repo(tmp_path)
    rel = f"docs/plans/{_SLUG}.md"
    _put(repo, rel)
    assert claims.claim_plan(_SLUG, cwd=str(repo), for_execution=True) is True
    assert "status: executing" in _git(repo, "show", f"HEAD:{rel}").stdout


def test_missing_slug_refuses_naming_where_it_looked(tmp_path, me, capsys):
    repo = _repo(tmp_path)
    assert claims.claim_plan(_SLUG, cwd=str(repo), for_execution=True) is False
    err = capsys.readouterr().err
    assert f"docs/plans/{_SLUG}.md" in err
    assert f"docs/plans/[0-9][0-9][0-9][0-9]-[0-9][0-9]/{_SLUG}.md" in err
    assert claims.claim_artifact("plan", _SLUG, cwd=str(repo)) is True


def test_explicit_plan_path_wins_over_dated_resolution(tmp_path, me):
    repo = _repo(tmp_path)
    _put(repo, f"docs/plans/2026-12/{_SLUG}.md")
    other = f"state/audits/{_SLUG}.md"
    _put(repo, other)
    assert claims.claim_plan(_SLUG, cwd=str(repo), for_execution=True, plan_path=other) is True
    assert "status: executing" in _git(repo, "show", f"HEAD:{other}").stdout
    assert "status: reviewed" in (repo / f"docs/plans/2026-12/{_SLUG}.md").read_text(encoding="utf-8")


def test_session_shape_records_dated_plan_path(tmp_path, me):
    from coordinator_core.session import shape

    repo = _repo(tmp_path)
    rel = f"docs/plans/2026-12/{_SLUG}.md"
    _put(repo, rel)
    assert claims.claim_plan(_SLUG, cwd=str(repo)) is True
    parsed = json.loads(shape.session_shape_read("me-sid", str(repo)))
    assert parsed["plan"]["path"] == rel
