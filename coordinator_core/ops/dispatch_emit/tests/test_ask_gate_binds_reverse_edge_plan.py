"""A sizing with no `plan:` binds the accepted plan whose `sizing_object:` names it, instead of minting a plan-blitz baton."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

BATON = "state/handoffs/2026-12-08-hnd-other-slug-abc123.md"
PLAN = "docs/plans/2026-12/2026-12-08-hnd-other-slug-abc123.md"


@pytest.mark.cadence
@pytest.mark.spawns_process
def _git_init(repo) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())


def _baton(repo, sizing_rel: str = REL) -> None:
    path = repo / BATON
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\nid: hnd-other-slug-abc123\nsizing_object: "{sizing_rel}"\n---\n\nbaton\n', encoding="utf-8", newline="\n"
    )


def _plan_naming(repo, sizing_object: str, status: str = "executing") -> None:
    path = repo / PLAN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstatus: {status}\nsizing_object: '{sizing_object}'\n---\n\n## Tasks\n\n"
        "```yaml plan-tasks\n- id: A1\n  title: TA1\n  disposition: open\n  writes:\n    - some/A1.py\n```\n",
        encoding="utf-8",
        newline="\n",
    )


def _arrange(repo) -> None:
    _git_init(repo)
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED, baton=BATON)
    _baton(repo)


def _plans(repo) -> list[str]:
    return sorted(p.relative_to(repo).as_posix() for p in (repo / "docs" / "plans").rglob("*.md"))


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_plan_naming_the_sizing_is_bound_and_resumed(repo) -> None:  # noqa: F811
    _arrange(repo)
    _plan_naming(repo, REL)
    v = gate(repo, REL)
    assert v.halt is None
    assert v.resume_plan == PLAN
    assert _plans(repo) == [PLAN]
    assert yaml.safe_load((repo / REL).read_text(encoding="utf-8"))["plan"] == PLAN


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_backslash_sizing_object_still_binds(repo) -> None:  # noqa: F811
    _arrange(repo)
    _plan_naming(repo, REL.replace("/", "\\"))
    assert gate(repo, REL).resume_plan == PLAN
    assert _plans(repo) == [PLAN]


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_no_plan_naming_the_sizing_still_mints_a_baton(repo) -> None:  # noqa: F811
    _git_init(repo)
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED)
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus" and v.resume_plan is None
    assert v.baton["path"].startswith("state/handoffs/")


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_draft_plan_is_not_bound(repo) -> None:  # noqa: F811
    _arrange(repo)
    _plan_naming(repo, REL, status="draft")
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus" and v.resume_plan is None
    assert v.baton["path"].startswith("state/handoffs/")
    assert _plans(repo) == [PLAN]
    assert "plan" not in yaml.safe_load((repo / REL).read_text(encoding="utf-8"))


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_plan_naming_another_sizing_is_not_bound(repo) -> None:  # noqa: F811
    _arrange(repo)
    _plan_naming(repo, "state/sizings/2026-10-01-other.yaml")
    v = gate(repo, REL)
    assert v.halt is None and v.arm == "m_plus" and v.resume_plan is None
    assert v.baton["path"].startswith("state/handoffs/")
    assert _plans(repo) == [PLAN]
    assert "plan" not in yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
