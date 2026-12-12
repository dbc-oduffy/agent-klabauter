"""workflow.revise bind_plan on a halted run writes the sizing's plan link and names the refire, emitting nothing."""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_refire, halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.failed_fire_halt import HALT_RUN_FAILED
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

RUN = "ask-20261208T000000-abc123"
PLAN = "docs/plans/2026-12/2026-12-08-hnd-other-slug-abc123.md"
OTHER_PLAN = "docs/plans/2026-12/2026-12-08-hnd-unrelated-def456.md"


def _plan(repo, rel: str, sizing_object: str, status: str = "executing") -> bytes:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstatus: {status}\nsizing_object: '{sizing_object}'\n---\n\n## Tasks\n\n"
        "```yaml plan-tasks\n- id: A1\n  title: TA1\n  disposition: open\n  writes:\n    - some/A1.py\n```\n",
        encoding="utf-8",
        newline="\n",
    )
    return path.read_bytes()


def _halted_run(repo) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED)
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    halted_run.write_halt_marker(record_dir(repo, RUN), halted=HALT_RUN_FAILED, sizing_rel=REL)


def _record_files(repo) -> list[str]:
    root = record_dir(repo, RUN)
    return sorted(p.relative_to(repo).as_posix() for p in root.rglob("*") if p.is_file())


def _scripts(repo) -> list[str]:
    return sorted(p.relative_to(repo).as_posix() for p in (repo / "scratch").rglob("*.workflow.mjs")) if (repo / "scratch").is_dir() else []


def _sizing_bytes(repo) -> bytes:
    return (repo / REL).read_bytes()


def _bind(repo, plan: str = PLAN) -> dict:
    return rl._handler({"run_id": RUN, "bind_plan": plan}, repo_root=repo)


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_run_binds_the_plan_writes_the_edge_and_the_gate_resumes_it(repo) -> None:  # noqa: F811
    _halted_run(repo)
    plan_bytes = _plan(repo, PLAN, REL)
    scripts = _scripts(repo)
    records = _record_files(repo)
    assert "plan" not in yaml.safe_load(_sizing_bytes(repo))
    out = _bind(repo)
    assert out.get("ok") is True, out
    assert out["plan_bound"] == {"plan": PLAN, "sizing": REL}
    assert out["sizing_plan_written"] is True
    assert out["next"]["kind"] == "refire" and out["next"]["resume"]["run_id"] == RUN, out["next"]
    assert halt_refire.is_refire_next_action(out["next"]), out["next"]
    assert REL in json.dumps(out["next"])
    assert halted_run._read(record_dir(repo, RUN)).get("revised_at")
    assert yaml.safe_load(_sizing_bytes(repo))["plan"] == PLAN
    assert (repo / PLAN).read_bytes() == plan_bytes
    assert _scripts(repo) == scripts
    assert _record_files(repo) == records
    v = gate(repo, REL)
    assert v.halt is None and v.resume_plan == PLAN


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_run_whose_sizing_already_names_the_plan_is_a_no_write_ok(repo) -> None:  # noqa: F811
    _halted_run(repo)
    _plan(repo, PLAN, REL)
    assert _bind(repo).get("ok") is True
    after_first = _sizing_bytes(repo)
    out = _bind(repo)
    assert out.get("ok") is True and out["sizing_plan_written"] is False, out
    assert _sizing_bytes(repo) == after_first


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_run_refuses_a_plan_naming_another_sizing_and_writes_nothing(repo) -> None:  # noqa: F811
    _halted_run(repo)
    other = "state/sizings/2026-10-01-other.yaml"
    (repo / other).write_text(yaml.safe_dump({"schema": "sizing-object"}), encoding="utf-8")
    _plan(repo, PLAN, other)
    sizing, files = _sizing_bytes(repo), _record_files(repo)
    out = _bind(repo)
    assert "error" in out and "not the plan's sizing" in out["error"], out
    assert _sizing_bytes(repo) == sizing and _record_files(repo) == files


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_run_refuses_when_the_sizing_names_a_different_plan_and_writes_nothing(repo) -> None:  # noqa: F811
    _halted_run(repo)
    _plan(repo, OTHER_PLAN, REL)
    _plan(repo, PLAN, REL)
    doc = yaml.safe_load(_sizing_bytes(repo))
    doc["plan"] = OTHER_PLAN
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    sizing, files = _sizing_bytes(repo), _record_files(repo)
    out = _bind(repo)
    assert "error" in out and "already names plan" in out["error"], out
    assert _sizing_bytes(repo) == sizing and _record_files(repo) == files


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_rebind_is_idempotent_when_the_layout_rewrites_the_plan_edge(repo, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.session import output_tree_layout

    real = output_tree_layout.layout_edge
    flat = "docs/plans/2026-12-08-hnd-other-slug-abc123.md"
    monkeypatch.setattr(
        output_tree_layout, "layout_edge", lambda root, rel: flat if rel in (PLAN, flat) else real(root, rel)
    )
    _halted_run(repo)
    _plan(repo, PLAN, REL)
    first = _bind(repo)
    assert first.get("ok") is True and first["plan_bound"]["plan"] == flat, first
    assert yaml.safe_load(_sizing_bytes(repo))["plan"] == flat
    second = _bind(repo)
    assert second.get("ok") is True and second["sizing_plan_written"] is False, second


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_halted_run_refuses_a_draft_plan_and_writes_nothing(repo) -> None:  # noqa: F811
    _halted_run(repo)
    _plan(repo, PLAN, REL, status="draft")
    sizing = _sizing_bytes(repo)
    out = _bind(repo)
    assert "error" in out and "status" in out["error"], out
    assert _sizing_bytes(repo) == sizing


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_resumed_run_is_not_bound_as_halted_and_writes_nothing(repo) -> None:  # noqa: F811
    _halted_run(repo)
    _plan(repo, PLAN, REL)
    assert halted_run.mark_resumed(record_dir(repo, RUN))
    sizing = _sizing_bytes(repo)
    out = _bind(repo)
    assert "error" in out and "minted-only" in out["error"], out
    assert _sizing_bytes(repo) == sizing
