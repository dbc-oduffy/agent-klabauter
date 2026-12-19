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


def _touch_plan(repo, rel: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nstatus: executing\n---\n", encoding="utf-8", newline="\n")


def _no_glob(monkeypatch) -> None:
    from pathlib import Path

    def refuse(*_a, **_k):
        raise AssertionError("the plans folder was globbed")

    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, refuse)


def test_the_plan_in_its_month_folder_is_found_without_a_glob(repo, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate

    _baton(repo)
    _touch_plan(repo, PLAN)
    _no_glob(monkeypatch)
    assert ask_gate._baton_plan_paths(repo, {"baton": BATON}) == [repo / PLAN]


def test_a_flat_plan_is_found(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate

    _baton(repo)
    flat = "docs/plans/2026-12-08-hnd-other-slug-abc123.md"
    _touch_plan(repo, flat)
    assert ask_gate._baton_plan_paths(repo, {"baton": BATON}) == [repo / flat]


def test_two_dates_return_the_later_first_and_another_batons_plan_is_not_returned(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate

    _baton(repo)
    early, late = PLAN, "docs/plans/2026-12/2026-12-09-hnd-other-slug-abc123.md"
    for rel in (early, late, "docs/plans/2026-12/2026-12-08-hnd-another-slug-fff000.md"):
        _touch_plan(repo, rel)
    assert ask_gate._baton_plan_paths(repo, {"baton": BATON}) == [repo / late, repo / early]


def test_the_date_comes_from_created_then_the_baton_name_then_the_sizing_name(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate

    baton = repo / "state/handoffs/undated.md"
    baton.parent.mkdir(parents=True, exist_ok=True)
    baton.write_text("---\nid: hnd-other-slug-abc123\n---\n", encoding="utf-8", newline="\n")
    _touch_plan(repo, PLAN)
    sizing = {"baton": "state/handoffs/undated.md"}
    assert ask_gate._baton_plan_paths(repo, sizing) == []
    assert ask_gate._baton_plan_paths(repo, sizing, "state/sizings/2026-12/2026-12-08-x.yaml") == [repo / PLAN]
    baton.write_text("---\nid: hnd-other-slug-abc123\ncreated: 2026-12-08\n---\n", encoding="utf-8", newline="\n")
    assert ask_gate._baton_plan_paths(repo, sizing) == [repo / PLAN]


def test_a_plan_written_long_after_its_baton_is_not_looked_for(repo) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import ask_gate

    _baton(repo)
    _touch_plan(repo, "docs/plans/2028-01-15-hnd-other-slug-abc123.md")
    assert ask_gate._baton_plan_paths(repo, {"baton": BATON}) == []
