"""Tests for plan_landing_batons: which batons a landed plan owns, the landing sha, and the ship."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.plan_landing_batons import (
    batons_for_plan,
    landing_sha,
    ship_landed_plan_batons,
)
from coordinator_core.testing import git_setup
from coordinator_core.ops.tests.test_handoff_correct_body import _AUTHOR_SESSION, _make_git_repo

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"
DID = "dlv-landing-test"
PLAN = "docs/plans/2026-12/2026-12-02-landing-test.md"
BODY = (
    "\n## What this covers\n\n"
    "A realistically sized section standing in for the prose ahead of the ledger block, so the "
    "ledger append's disambiguation window stays far under the body-size ratio bound.\n\n"
    "## Session Ledger\n\n"
    "<!-- Format: YYYY-MM-DD | <sid6> | <tshirt> | <Nd / No> | <summary> -->\n"
)


@pytest.fixture(autouse=True)
def session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _AUTHOR_SESSION)


def _plan(repo: Path, deliverable_id: str = DID, rows: str = "") -> str:
    fm_id = f"deliverable_id: {deliverable_id}\n" if deliverable_id else ""
    text = f"---\ntitle: t\nstatus: landed\n{fm_id}---\n\n# Plan\n{rows}"
    path = repo / PLAN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


def _baton(repo: Path, rel: str, *, did: str = "", plan: str = "", state: str = "in_flight") -> str:
    lines = [
        'title: "Baton"',
        "status: claimed",
        "claimed_at: 2026-07-05T12:00:00Z",
        f"authoring_session: {_AUTHOR_SESSION}",
        f"claimed_by: {_AUTHOR_SESSION}",
        f"deployment_state: {state}",
        "created: 2026-07-05",
        "branch: main",
        "predecessor: none",
        "category: infra",
        "summary: fixture baton",
    ]
    if did:
        lines.append(f"deliverable_id: {did}")
    if plan:
        lines.append(f"governing_plan: {plan}")
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "\n".join(lines) + "\n---" + BODY, encoding="utf-8")
    return rel


PER_PLAN = "state/handoffs/2026-12/landing-test.md"
ROADMAP = "state/handoffs/2026-12-02T0000_roadmap-landing-test.md"


def test_per_plan_and_roadmap_batons_with_the_plans_id_are_both_found_and_shipped(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did=DID)
    _baton(repo, ROADMAP, did=DID)

    assert batons_for_plan(repo, PLAN) == sorted([PER_PLAN, ROADMAP])
    result = ship_landed_plan_batons(repo, PLAN, SHA)

    assert result["status"] == "ran", result
    assert result["batons"] == sorted([PER_PLAN, ROADMAP])
    for rel in (PER_PLAN, ROADMAP):
        text = (repo / rel).read_text(encoding="utf-8")
        assert "deployment_state: shipped" in text
        assert f"shipped_in: '{SHA[:8]}'" in text


def test_foreign_deliverable_baton_is_untouched(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did=DID)
    _baton(repo, "state/handoffs/foreign.md", did="dlv-someone-else")
    before = (repo / "state/handoffs/foreign.md").read_bytes()

    assert batons_for_plan(repo, PLAN) == [PER_PLAN]
    assert ship_landed_plan_batons(repo, PLAN, SHA)["status"] == "ran"
    assert (repo / "state/handoffs/foreign.md").read_bytes() == before


def test_already_shipped_baton_is_skipped(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did=DID, state="shipped")
    _baton(repo, ROADMAP, did=DID)
    before = (repo / PER_PLAN).read_bytes()

    assert batons_for_plan(repo, PLAN) == [ROADMAP]
    assert ship_landed_plan_batons(repo, PLAN, SHA)["status"] == "ran"
    assert (repo / PER_PLAN).read_bytes() == before


def test_rerun_is_not_applicable_once_every_baton_is_shipped(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did=DID)
    assert ship_landed_plan_batons(repo, PLAN, SHA)["status"] == "ran"
    after = (repo / PER_PLAN).read_bytes()

    again = ship_landed_plan_batons(repo, PLAN, SHA)

    assert again["status"] == "not-applicable", again
    assert (repo / PER_PLAN).read_bytes() == after


@pytest.mark.parametrize("plan_id", ["", "dlv-placeholder-replace-with-real-id", "not-a-dlv-id"])
def test_plan_without_a_valid_id_joins_on_governing_plan_only(tmp_path: Path, plan_id: str) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo, deliverable_id=plan_id)
    _baton(repo, "state/handoffs/unlinked.md")
    _baton(repo, "state/handoffs/other-unlinked.md", did=plan_id)
    _baton(repo, PER_PLAN, plan=PLAN)

    assert batons_for_plan(repo, PLAN) == [PER_PLAN]
    before = (repo / "state/handoffs/unlinked.md").read_bytes()
    assert ship_landed_plan_batons(repo, PLAN, SHA)["status"] == "ran"
    assert (repo / "state/handoffs/unlinked.md").read_bytes() == before


def test_governing_plan_joins_a_baton_with_a_different_id(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did="dlv-other", plan=PLAN)

    assert batons_for_plan(repo, PLAN) == [PER_PLAN]


def test_no_baton_is_not_applicable(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)

    result = ship_landed_plan_batons(repo, PLAN, SHA)

    assert result == {"status": "not-applicable", "detail": "plan has no unshipped baton", "batons": []}


def test_empty_sha_is_not_applicable_and_ships_nothing(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    _plan(repo)
    _baton(repo, PER_PLAN, did=DID)
    before = (repo / PER_PLAN).read_bytes()

    assert ship_landed_plan_batons(repo, PLAN, "")["status"] == "not-applicable"
    assert (repo / PER_PLAN).read_bytes() == before


@pytest.mark.parametrize(
    ("scenario", "plan_changed", "shipped", "ship_status"),
    [
        ("non-final", True, [], None),
        ("linked-plans", True, [], None),
        ("final", True, [ROADMAP, PER_PLAN], "ran"),
        ("skip", True, [PER_PLAN], "ran"),
        ("partial", True, [ROADMAP], "failed"),
        ("stamp-only", True, [], "not-applicable"),
        ("no-op", False, [], "not-applicable"),
        ("peer-edit", False, [], "not-applicable"),
    ],
)
def test_resolve_reports_uncommitted_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
    plan_changed: bool, shipped: list[str], ship_status: str | None,
) -> None:
    import asyncio
    import subprocess

    from coordinator_core.ipc import get_op_handler
    from coordinator_core.ops.tests.test_plan_tasks_mutate import _PLAN_WITH_TASKS, _valid_task
    from coordinator_core.win_portability import no_console_creationflags

    import yaml

    repo = _make_git_repo(tmp_path)

    def git(*args: str) -> bytes:
        return git_setup.check_output(["git", *args], cwd=repo, **no_console_creationflags())

    plan = repo / PLAN
    if scenario == "linked-plans":
        external = tmp_path / "shared-plans"
        external.mkdir()
        (repo / "docs").mkdir(exist_ok=True)
        try:
            (repo / "docs/plans").symlink_to(external, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Cannot make a directory link here ({exc})")
    plan.parent.mkdir(parents=True)
    plan_text = _PLAN_WITH_TASKS.replace('status: draft', f'status: draft\ndeliverable_id: {DID}')
    if scenario in ("non-final", "linked-plans"):
        plan_text = plan_text.replace("\n```\n", "\n" + yaml.safe_dump([_valid_task()]) + "```\n", 1)
    if scenario not in ("stamp-only", "no-op", "peer-edit"):
        _baton(repo, ROADMAP, did=DID, state="shipped" if scenario == "skip" else "in_flight")
        _baton(repo, PER_PLAN, did=DID)
    if scenario == "partial":
        path = repo / PER_PLAN
        path.write_text(
            path.read_text(encoding="utf-8").replace("status: claimed", "status: invalid"),
            encoding="utf-8",
        )
    plan.write_text(plan_text, encoding="utf-8")

    head = git("rev-parse", "HEAD")
    resolve = get_op_handler("plan.tasks.mutate")
    assert resolve is not None
    params = {
        "verb": "resolve", "plan_path": PLAN, "id": "C1", "disposition": "coded",
        "disposition_ref": head.decode().strip(),
    }
    monkeypatch.chdir(tmp_path)
    if scenario in ("stamp-only", "no-op", "peer-edit"):
        assert asyncio.run(resolve(params, repo_root=repo / ".git"))["landed_stamp"] == "ok"
        if scenario == "stamp-only":
            plan.write_text(
                plan.read_text(encoding="utf-8").replace("status: landed", "status: draft"),
                encoding="utf-8",
            )

    def contents() -> dict[str, bytes]:
        return {rel: (repo / rel).read_bytes() for rel in (PLAN, ROADMAP, PER_PLAN)
                if (repo / rel).exists()}

    if scenario == "peer-edit":
        from coordinator_core.execute_plan_assemble import close_out_and_stamp

        locked_rmw = close_out_and_stamp.locked_rmw

        def peer_then_stamp(target, mutate, **kwargs):
            locked_rmw(target, lambda old: old + "\nA peer edited the plan.\n", **kwargs)
            return locked_rmw(target, mutate, **kwargs)

        monkeypatch.setattr(close_out_and_stamp, "locked_rmw", peer_then_stamp)

    before = contents()
    if scenario == "peer-edit":
        before[PLAN] += b"\nA peer edited the plan.\n"
    refs = git("show-ref")
    index = (repo / ".git" / "index").read_bytes()
    result = asyncio.run(resolve(params, repo_root=repo / ".git"))
    after = contents()
    changed = {rel for rel in before.keys() | after.keys() if before.get(rel) != after.get(rel)}
    assert result["exit_code"] == 0, result
    assert changed == set(([PLAN] if plan_changed else []) + shipped), result
    assert result["uncommitted_paths"] == ([PLAN] if plan_changed else []) + shipped, result
    if ship_status is None:
        assert "landed_stamp" not in result
        assert "batons_shipped" not in result
    else:
        assert result["landed_stamp"] == "ok"
        assert result["batons_shipped"]["status"] == ship_status
        if scenario == "partial":
            assert result["batons_shipped"]["batons"] == [ROADMAP, PER_PLAN]
            assert PER_PLAN in result["batons_shipped"]["detail"]
    assert git("rev-parse", "HEAD") == head
    assert git("show-ref") == refs
    assert (repo / ".git" / "index").read_bytes() == index


def _rows(*pairs: tuple) -> str:
    out = ["", "```yaml plan-tasks"]
    for i, (disposition, ref) in enumerate(pairs):
        out += [f"- id: C{i}", f"  disposition: {disposition}"]
        if ref:
            out.append(f"  disposition_ref: {ref}")
    out.append("```")
    return "\n".join(out) + "\n"


def test_landing_sha_is_the_newest_coded_rows_ref(tmp_path: Path) -> None:
    text = _plan(tmp_path, rows=_rows(("coded", OTHER_SHA), ("coded", SHA), ("open", "")))

    assert landing_sha(tmp_path, text) == SHA


def test_landing_sha_ignores_a_non_sha_ref_and_a_non_coded_row(tmp_path: Path) -> None:
    text = _plan(tmp_path, rows=_rows(("coded", OTHER_SHA), ("coded", "docs/x.md"), ("spun_off", SHA)))

    assert landing_sha(tmp_path, text) == OTHER_SHA


def test_landing_sha_falls_back_to_head(tmp_path: Path) -> None:
    import subprocess

    repo = _make_git_repo(tmp_path)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()

    assert landing_sha(repo, _plan(repo)) == head


def test_landing_sha_without_a_repo_or_rows_is_none(tmp_path: Path) -> None:
    assert landing_sha(tmp_path, "---\nstatus: landed\n---\n# Plan\n") is None
