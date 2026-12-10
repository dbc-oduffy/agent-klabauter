"""workflow.revise `add_writes`: a witnessed, owner-checked admission of a path outside a run's writes.

Each case drives `requirements_ledger._handler` (the `workflow.revise` op). An admitted path reaches the
widen record `land_run` stages from, the review write set and the plan row's `writes`; a refusal writes nothing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.ops.dispatch_emit import in_run_widen, land_run, run_add_writes
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.run_write_set import run_write_set_full
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

RUN = "ask-20261209T000000-abc123"
SIZING_REL = "state/sizings/2026-12-09-add-writes.yaml"
PLAN_REL = "docs/plans/2026-12-09-add-writes.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"
WITNESS = "em-session-1"

PLAN = f"""---
title: p
created: 2026-12-09
grouping_approvals:
  do:
    status: pending
  spun_off:
    status: pending
  defer:
    status: pending
  ruled_out:
    status: pending
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  writes:
    - {INSIDE}
```
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )


@pytest.fixture(autouse=True)
def _witnessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: WITNESS)
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {})


@pytest.fixture
def world(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for rel in (INSIDE, OUTSIDE):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("V = 1\n", encoding="utf-8", newline="\n")
    (root / PLAN_REL).parent.mkdir(parents=True)
    (root / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    (root / SIZING_REL).parent.mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}], "plan": PLAN_REL,
    }
    (root / SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING_REL, ask_text="a raw ask")
    record = measured_rev_record_path(root, RUN).parent
    record.mkdir(parents=True, exist_ok=True)
    manifest = {"plan_rel": PLAN_REL, "review_declared_paths": [INSIDE], "rows": [{"id": "C1", "writes": [INSIDE], "writes_under": []}]}
    (record / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    return root


def _call(root: Path, entries) -> dict:
    return rl._handler({"run_id": RUN, "add_writes": entries}, repo_root=root)


def _nothing_written(root: Path) -> None:
    d = rl.run_dir(root, RUN)
    assert in_run_widen.widened_paths(d) == []
    assert run_add_writes.read([d]) == []
    assert OUTSIDE not in (root / PLAN_REL).read_text(encoding="utf-8")


def test_add_writes_admits_a_path_into_the_landing_overlay_and_review_slice(world: Path) -> None:
    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "EM revise: reuse"}])

    assert reply.get("ok") is True, reply
    assert reply["add_writes"] == [{"chunk": "C1", "path": OUTSIDE, "reason": "EM revise: reuse", "witness": WITNESS}]
    d = rl.run_dir(world, RUN)
    assert OUTSIDE in in_run_widen.widened_paths(d)
    assert OUTSIDE in land_run._resume_recorded_paths(world, d, None)
    assert OUTSIDE in run_write_set_full(world, RUN, "other-session")[0]
    assert OUTSIDE in (world / PLAN_REL).read_text(encoding="utf-8")
    line = json.loads((d / run_add_writes.ADD_WRITES_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert line["witness"] == WITNESS and line["chunk"] == "C1" and line["reason"] == "EM revise: reuse"


def test_a_path_owned_by_another_live_run_is_refused_with_nothing_written(world: Path, monkeypatch) -> None:
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {p: "warp-other-run" for p in paths})

    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}])

    assert "owned by live run warp-other-run" in reply["error"], reply
    _nothing_written(world)


def test_a_path_this_run_owns_is_not_foreign(world: Path, monkeypatch) -> None:
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {p: RUN for p in paths})

    assert _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}]).get("ok") is True


@pytest.mark.parametrize("unresolvable", ["raise", "empty"])
def test_there_is_no_add_without_a_witness(world: Path, monkeypatch, unresolvable: str) -> None:
    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom if unresolvable == "raise" else (lambda cwd=None: ""))

    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}])

    assert "witness" in reply["error"], reply
    _nothing_written(world)


@pytest.mark.parametrize(
    "entry",
    [
        {"path": OUTSIDE, "reason": "r"},
        {"chunk": "C1", "reason": "r"},
        {"chunk": "C1", "path": OUTSIDE},
        {"chunk": "C9", "path": OUTSIDE, "reason": "r"},
    ],
)
def test_a_malformed_entry_or_a_chunk_off_the_spine_is_refused(world: Path, entry: dict) -> None:
    reply = _call(world, [entry])

    assert "add_writes" in reply["error"], reply
    _nothing_written(world)


def test_add_writes_on_a_run_that_is_not_emitted_is_refused(world: Path) -> None:
    reply = rl._handler({"run_id": "ask-20261209T000000-fffff0", "add_writes": [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}]}, repo_root=world)

    assert "emitted run" in reply["error"], reply


def test_add_writes_does_not_combine_with_unwiden(world: Path) -> None:
    reply = rl._handler(
        {"run_id": RUN, "unwiden": [{"row": "W1", "reason": "r"}], "add_writes": [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}]},
        repo_root=world,
    )

    assert "unwiden combines" in reply["error"], reply


def test_add_writes_is_a_declared_param_of_the_op(world: Path) -> None:
    assert "add_writes" in {f.name for f in rl._PARAMS}


def test_an_unstampable_chunk_is_refused_not_routed_to_a_w_row(world: Path) -> None:
    plan = world / PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8").replace(f"    - {INSIDE}\n", f"    - {INSIDE}\n- id: C2\n  title: second\n", 1),
        encoding="utf-8", newline="\n",
    )
    before = plan.read_text(encoding="utf-8")

    reply = _call(world, [{"chunk": "C2", "path": OUTSIDE, "reason": "r"}])

    assert "cannot stamp" in reply["error"] and "C2" in reply["error"], reply
    _nothing_written(world)
    assert plan.read_text(encoding="utf-8") == before
    assert "Engine-written" not in plan.read_text(encoding="utf-8")


def test_an_add_paths_widening_reaches_the_overlay_and_landing_set(world: Path) -> None:
    reply = rl._handler({"run_id": RUN, "add_paths": [OUTSIDE]}, repo_root=world)

    assert "error" not in reply, reply
    d = rl.run_dir(world, RUN)
    assert OUTSIDE in in_run_widen.widened_paths(d)
    assert OUTSIDE in land_run._resume_recorded_paths(world, d, None)


def test_describe_names_both_verbs_and_the_distinction() -> None:
    from coordinator_core.contract.op_contract import build_contract

    text = build_contract("workflow.revise").description
    flat = " ".join(text.split())
    paths_item = flat[flat.index("`add_paths` ("):flat.index("`add_writes` (")]
    writes_item = flat[flat.index("`add_writes` ("):flat.index("`unwiden` (")]
    assert "add_writes" in paths_item and "W<n>" in paths_item
    assert "add_paths" in writes_item and "ALREADY MADE" in writes_item
