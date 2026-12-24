"""Tests for the plan.tasks.mutate ``clear-gate`` verb.

Pins: a gate with no ``cleared`` key becomes ``cleared: true`` + ``closure_evidence``
and the row then reads as dispatchable; empty evidence refuses with the plan bytes
unchanged; a second call is ``applied: False``; ambiguous and absent matches refuse.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.tests.test_plan_tasks_mutate import _make_git_repo, _seed_plan

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_ROW_GATED = """\
- id: C1
  title: Gated chunk
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  external_gate:
    - owner_repo: coordinator-content-repo
      condition: DoE lands the flip
      requires: commit-in-owner-repo
      blocks: execution
  body: |
    Do the thing.
"""

_PLAN = """\
---
title: "Gate Plan"
status: draft
---

# Gate Plan

## Tasks

```yaml plan-tasks
{rows}```

## Trailer
"""

_FM_PLAN = """\
---
title: "Gate Plan"
status: draft
external_gate:
  - id: g1
    row: C1
    owner_repo: coordinator-content-repo
    condition: DoE lands the flip
    blocks: execution
    cleared: false
---

# Gate Plan

## Tasks

```yaml plan-tasks
- id: C1
  title: Gated chunk
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  body: |
    Do the thing.
```

## Trailer
"""


def _call(repo: Path, plan: Path, **extra) -> dict:
    params = {"verb": "clear-gate", "plan_path": str(plan), "id": "C1",
              "owner_repo": "coordinator-content-repo", "evidence": "DoE commit abc1234 landed the flip"}
    params.update(extra)
    return asyncio.run(_handler(params, repo_root=repo / ".git"))


def _excluded(plan: Path) -> list:
    exclusions: list = []
    read_spine(plan, exclusions)
    return [e["id"] for e in exclusions]


def test_row_level_gate_clears_and_row_is_dispatchable(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_GATED))
    assert _excluded(plan) == ["C1"]

    result = _call(repo, plan)

    assert result["exit_code"] == 0, result
    assert result["applied"] is True
    text = plan.read_text(encoding="utf-8")
    assert "cleared: true" in text
    assert "closure_evidence: DoE commit abc1234 landed the flip" in text
    assert _excluded(plan) == []


def test_empty_evidence_refuses_bytes_unchanged(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_GATED))
    before = plan.read_bytes()

    for ev in ("", "   "):
        result = _call(repo, plan, evidence=ev)
        assert result["exit_code"] == 1, result
        assert result["applied"] is False
    assert plan.read_bytes() == before


def test_second_call_is_not_applied(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_GATED))
    assert _call(repo, plan)["applied"] is True
    after_first = plan.read_bytes()

    again = _call(repo, plan)

    assert again["exit_code"] == 0, again
    assert again["applied"] is False
    assert plan.read_bytes() == after_first


def test_unknown_row_and_no_matching_gate_refuse(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_GATED))
    before = plan.read_bytes()

    assert _call(repo, plan, id="C9")["exit_code"] == 1
    miss = _call(repo, plan, owner_repo="other-repo")
    assert miss["exit_code"] == 1 and "no external_gate matches" in miss["error"]
    assert plan.read_bytes() == before


def test_two_gates_one_owner_repo_refuse_naming_them(tmp_path):
    repo = _make_git_repo(tmp_path)
    rows = _ROW_GATED.replace(
        "      blocks: execution\n",
        "      blocks: execution\n    - owner_repo: coordinator-content-repo\n      condition: second\n"
        "      blocks: execution\n",
    )
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=rows))
    before = plan.read_bytes()

    result = _call(repo, plan)

    assert result["exit_code"] == 1
    assert "2 external_gate entries match" in result["error"]
    assert "gate_index=1" in result["error"] and "gate_index=2" in result["error"]
    assert plan.read_bytes() == before


def _two_gate_plan(repo: Path, approved: bool = False) -> Path:
    rows = _ROW_GATED.replace(
        "      blocks: execution\n",
        "      blocks: execution\n    - owner_repo: coordinator-content-repo\n      condition: DoE lands the flip too\n"
        "      blocks: execution\n",
    )
    text = _PLAN.format(rows=rows)
    return _seed_plan(repo, "g.md", _approved(text) if approved else text)


def _gate_states(plan: Path) -> list:
    rows = yaml.safe_load(_spine(plan.read_text(encoding="utf-8")))
    return [g.get("cleared") is True for g in rows[0]["external_gate"]]


def test_condition_exact_beats_prefix_and_clears_only_that_gate(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)

    result = _call(repo, plan, condition="DoE lands the flip")

    assert result["exit_code"] == 0 and result["applied"] is True, result
    assert _gate_states(plan) == [True, False]


def test_condition_unique_prefix_clears_only_that_gate(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)

    result = _call(repo, plan, condition="DoE lands the flip t")

    assert result["exit_code"] == 0 and result["applied"] is True, result
    assert _gate_states(plan) == [False, True]


def test_ambiguous_or_unmatched_condition_refuses_naming_gate_index(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)
    before = plan.read_bytes()

    ambiguous = _call(repo, plan, condition="DoE")
    unmatched = _call(repo, plan, condition="nothing like it")

    for result in (ambiguous, unmatched):
        assert result["exit_code"] == 1
        assert "gate_index=1" in result["error"] and "gate_index=2" in result["error"]
    assert plan.read_bytes() == before


def test_gate_index_selects_and_out_of_range_refuses(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)
    before = plan.read_bytes()

    assert _call(repo, plan, gate_index=3)["exit_code"] == 1
    assert _call(repo, plan, gate_index=0)["exit_code"] == 1
    assert _call(repo, plan, gate_index="x")["exit_code"] == 1
    assert plan.read_bytes() == before

    result = _call(repo, plan, gate_index=2)

    assert result["exit_code"] == 0 and result["applied"] is True, result
    assert _gate_states(plan) == [False, True]


def test_condition_and_gate_index_together_refused_bytes_unchanged(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)
    before = plan.read_bytes()

    result = _call(repo, plan, condition="anything", gate_index=2)

    assert result["exit_code"] == 1 and "not both" in result["error"], result
    assert plan.read_bytes() == before


def test_unknown_selector_key_refused_by_name_bytes_unchanged(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo)
    before = plan.read_bytes()

    for key in ("index", "entry"):
        result = _call(repo, plan, **{key: 1})
        assert result["exit_code"] == 1 and repr(key) in result["error"], result
    assert plan.read_bytes() == before


def test_single_gate_with_mismatched_condition_refuses(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_GATED))
    before = plan.read_bytes()

    assert _call(repo, plan, condition="something else")["exit_code"] == 1
    assert plan.read_bytes() == before


def test_selected_clear_keeps_approval_stamp(tmp_path):
    from coordinator_core.frontmatter.primitives import approval_body_sha, check_approved_body

    repo = _make_git_repo(tmp_path)
    plan = _two_gate_plan(repo, approved=True)
    approved = plan.read_text(encoding="utf-8")

    result = _call(repo, plan, condition="DoE lands the flip t")

    assert result["exit_code"] == 0 and result["applied"] is True, result
    text = plan.read_text(encoding="utf-8")
    assert f"approved_body_sha: {approval_body_sha(text)}" in text.split("---")[1].replace('"', "")
    assert check_approved_body(text)[0] == "ok"
    assert _gate_states(plan) == [False, True]


def test_frontmatter_gate_with_row_clears(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "fm.md", _FM_PLAN)
    assert _excluded(plan) == ["C1"]

    result = _call(repo, plan)

    assert result["exit_code"] == 0 and result["applied"] is True, result
    text = plan.read_text(encoding="utf-8")
    assert "cleared: true" in text and "cleared: false" not in text
    assert text.count("## Trailer") == 1 and "title: Gate Plan" in text.replace('"', "")
    assert _excluded(plan) == []
    assert _call(repo, plan)["applied"] is False


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _resolve(repo: Path, plan: Path, task_id: str, **extra) -> dict:
    params = {"verb": "resolve", "plan_path": str(plan), "id": task_id, "disposition": "coded"}
    params.update(extra)
    return asyncio.run(_handler(params, repo_root=repo / ".git"))


def _gated_row(task_id: str) -> str:
    return _ROW_GATED.replace("id: C1", f"id: {task_id}")


def test_coded_resolve_clears_own_gate_so_close_out_accepts_ref(tmp_path):
    from coordinator_core.execute_plan_assemble.close_out_and_stamp import (
        DISPOSITION_REF_GATED,
        _disposition_ref_evidence,
    )

    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_gated_row("C1") + _gated_row("C2")))
    sha = _head(repo)

    result = _resolve(repo, plan, "C1", disposition_ref=sha)

    assert result["exit_code"] == 0, result
    rows = yaml.safe_load(plan.read_text(encoding="utf-8").split("```yaml plan-tasks\n")[1].split("```")[0])
    by_id = {r["id"]: r for r in rows}
    gate = by_id["C1"]["external_gate"][0]
    assert gate["cleared"] is True and sha in gate["closure_evidence"]
    assert "cleared" not in by_id["C2"]["external_gate"][0]
    verified, rejections = _disposition_ref_evidence(rows, repo)
    assert verified == {"C1"} and DISPOSITION_REF_GATED not in rejections.values()


def test_coded_resolve_with_unverifiable_ref_leaves_gate_open(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_gated_row("C1")))

    result = _resolve(repo, plan, "C1", disposition_ref="deadbeefdeadbeef")

    assert result["exit_code"] == 0, result
    assert "cleared" not in plan.read_text(encoding="utf-8").split("## Trailer")[0].split("external_gate:")[1]


_ROW_STRING_GATE = """\
- id: {id}
  title: Gated chunk
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  external_gate:
    - DoE-must-land-the-flip
  body: |
    Do the thing.
"""

_ROW_PLAIN = """\
- id: {id}
  title: Plain chunk
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  body: |
    Do the thing.
"""

_FM_MULTI_PLAN = """\
---
title: "Gate Plan"
status: draft
external_gate:
  - id: own
    row: C1
    owner_repo: coordinator-content-repo
    condition: own row gate
    blocks: execution
  - id: other
    row: C2
    owner_repo: coordinator-content-repo
    condition: other row gate
    blocks: execution
  - id: wide
    owner_repo: coordinator-content-repo
    condition: plan wide gate
    blocks: execution
---

# Gate Plan

## Tasks

```yaml plan-tasks
{rows}```

## Trailer
"""


def _fm_gates(plan: Path) -> dict:
    fm = yaml.safe_load(plan.read_text(encoding="utf-8").split("---")[1])
    return {g["id"]: g for g in fm["external_gate"]}


def _uncleared(plan: Path) -> list:
    """Ids of rows `_has_uncleared_execution_gate` still reads as gated (disposition ignored)."""
    from coordinator_core.ops.dispatch_emit.spine_read import (
        _frontmatter_external_gates,
        _has_uncleared_execution_gate,
        load_rows_memo,
    )

    text = plan.read_text(encoding="utf-8")
    rows = [r for r in load_rows_memo(text).rows if isinstance(r, dict)]
    fm = _frontmatter_external_gates(text, {r["id"] for r in rows})
    return [r["id"] for r in rows if _has_uncleared_execution_gate(r, tuple(fm.get(r["id"], ())))]


def test_coded_resolve_clears_own_string_form_gate(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(
        rows=_ROW_STRING_GATE.format(id="C1") + _ROW_STRING_GATE.format(id="C2")))
    assert _uncleared(plan) == ["C1", "C2"]
    sha = _head(repo)

    result = _resolve(repo, plan, "C1", disposition_ref=sha)

    assert result["exit_code"] == 0, result
    assert _uncleared(plan) == ["C2"]


def test_coded_resolve_clears_own_frontmatter_gate_only(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _FM_MULTI_PLAN.format(
        rows=_ROW_PLAIN.format(id="C1") + _ROW_PLAIN.format(id="C2")))
    assert _uncleared(plan) == ["C1", "C2"]
    sha = _head(repo)

    result = _resolve(repo, plan, "C1", disposition_ref=sha)

    assert result["exit_code"] == 0, result
    gates = _fm_gates(plan)
    assert gates["own"]["cleared"] is True and sha in gates["own"]["closure_evidence"]
    assert "cleared" not in gates["other"] and "cleared" not in gates["wide"]
    assert _uncleared(plan) == ["C2"]


def test_non_coded_resolve_leaves_gates_open(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _FM_MULTI_PLAN.format(
        rows=_gated_row("C1") + _ROW_PLAIN.format(id="C2")))
    before = _fm_gates(plan)

    result = _resolve(repo, plan, "C1", disposition="voided", reason="no longer needed")

    assert result["exit_code"] == 0, result
    assert _fm_gates(plan) == before
    assert "cleared" not in plan.read_text(encoding="utf-8").split("## Tasks")[1]
    assert _uncleared(plan) == ["C1", "C2"]


def test_coded_resolve_with_unverifiable_ref_leaves_frontmatter_gate_open(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _FM_MULTI_PLAN.format(
        rows=_ROW_PLAIN.format(id="C1") + _ROW_PLAIN.format(id="C2")))
    before = _fm_gates(plan)

    _resolve(repo, plan, "C1", disposition_ref="0" * 40)

    assert _fm_gates(plan) == before
    assert _uncleared(plan) == ["C1", "C2"]


def test_verb_list_error_names_clear_gate(tmp_path):
    repo = _make_git_repo(tmp_path)
    result = asyncio.run(_handler({"plan_path": "x"}, repo_root=repo / ".git"))
    assert "clear-gate" in result["error"]


_ROWS_COMMENTED = """\
# spine preamble comment
- id: C1
  title: 'Single-quoted title'
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  deferred: false
  external_gate:
    - owner_repo: coordinator-content-repo
      condition: "DoE lands the flip"
      requires: commit-in-owner-repo
      blocks: execution
  # comment between keys
  body: |
    Do the thing.
- id: C2
  title: "Double-quoted: with colon"   # trailing comment
  change_kind: script-edit
  surface: 'other/path.py'
  queue_scope: project
  deferred: false
  body: |
    Other thing.
"""


def _approved(text: str) -> str:
    from coordinator_core.frontmatter.primitives import stamp_approved_body_sha

    return stamp_approved_body_sha(text.replace("status: draft", "status: approved", 1))


def _spine(text: str) -> str:
    return text.split("```yaml plan-tasks\n")[1].split("```")[0]


def test_row_level_clear_keeps_untouched_bytes_and_approval_sha(tmp_path):
    from coordinator_core.frontmatter.primitives import approval_body_sha, check_approved_body

    repo = _make_git_repo(tmp_path)
    approved = _approved(_PLAN.format(rows=_ROWS_COMMENTED))
    plan = _seed_plan(repo, "g.md", approved)

    result = _call(repo, plan)

    assert result["exit_code"] == 0 and result["applied"] is True, result
    text = plan.read_text(encoding="utf-8")
    assert check_approved_body(text)[0] == "ok"
    assert f"approved_body_sha: {approval_body_sha(text)}" in text.split("---")[1].replace('"', "")
    old_spine, new_spine = _spine(approved), _spine(text)
    assert new_spine.startswith("# spine preamble comment\n")
    assert "# comment between keys" in new_spine
    assert new_spine.endswith(old_spine[old_spine.index("- id: C2"):])
    assert "title: 'Single-quoted title'" in new_spine


def test_frontmatter_clear_keeps_approval_sha(tmp_path):
    from coordinator_core.frontmatter.primitives import approval_body_sha, check_approved_body

    repo = _make_git_repo(tmp_path)
    approved = _approved(_FM_PLAN)
    plan = _seed_plan(repo, "fm.md", approved)

    result = _call(repo, plan)

    assert result["exit_code"] == 0 and result["applied"] is True, result
    text = plan.read_text(encoding="utf-8")
    assert approval_body_sha(text) == approval_body_sha(approved)
    assert check_approved_body(text)[0] == "ok"


def test_clear_gate_writes_only_shared_set_keys():
    from coordinator_core.frontmatter.primitives import GATE_CLEARANCE_KEYS
    from coordinator_core.ops.plan_tasks_mutate import _clearance_fields

    assert set(_clearance_fields("ev")) <= GATE_CLEARANCE_KEYS


_ROW_FOREIGN = """\
- id: E1
  title: Another repo lands it
  change_kind: script-edit
  surface: other/path.py
  queue_scope: project
  writes: []
  external_gate:
    - owner_repo: coordinator-content-repo
      condition: DoE lands the flip
      requires: landed-work
      blocks: execution
  body: |
    The owner repo lands this.
- id: C5
  title: Dependent chunk
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  writes:
    - some/path.py
  depends_on:
    - chunk: E1
      gate_kind: output-consumption-runtime
      note: reads what E1 lands
  body: |
    Do the thing.
"""


def test_clear_gate_on_foreign_landed_row_releases_dependent_not_the_row(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "g.md", _PLAN.format(rows=_ROW_FOREIGN))

    def _state() -> tuple:
        exclusions: list = []
        rows = read_spine(plan, exclusions)
        return [r.id for r in rows], {e["id"]: e["reason"] for e in exclusions}

    assert _state() == ([], {"E1": "external_gate", "C5": "transitive_gate_closure"})
    before = plan.read_bytes()
    assert _call(repo, plan, id="E1", evidence="")["exit_code"] == 1
    assert plan.read_bytes() == before

    result = _call(repo, plan, id="E1")

    assert result["exit_code"] == 0 and result["applied"] is True, result
    assert _state() == (["C5"], {"E1": "foreign-landed"})
