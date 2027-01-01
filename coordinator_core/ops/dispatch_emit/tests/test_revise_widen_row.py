"""workflow.revise `widen_row`: a witnessed, owner-checked prospective widening of one open plan row.

Each case drives `requirements_ledger._handler`. The path lands on the row's `writes` and in
`widen_row.jsonl`; `add_writes.jsonl` stays absent; a refusal writes nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.authoring_leaks import run_owner
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import in_run_widen, run_add_writes
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

RUN = "ask-20261209T000000-abc124"
SIZING_REL = "state/sizings/2026-12-09-widen-row.yaml"
PLAN_REL = "docs/plans/2026-12-09-widen-row.md"
INSIDE = "pkg/inside.py"
OUTSIDE = "pkg/outside.py"
OTHER = "pkg/other.py"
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
  change_kind: script-edit
  surface: {INSIDE}
  disposition: open
  writes:
    - {INSIDE}
- id: C2
  title: second
  change_kind: script-edit
  surface: {OTHER}
  writes:
    - {OTHER}
```
"""

CLOSED_ROW = f"""- id: C3
  title: closed
  change_kind: script-edit
  surface: pkg/third.py
  disposition: wont_do
  writes:
    - pkg/third.py
```
"""


def _git(root: Path, *args: str) -> None:
    git_setup.run(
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
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
    import json

    record = measured_rev_record_path(root, RUN).parent
    record.mkdir(parents=True, exist_ok=True)
    manifest = {"plan_rel": PLAN_REL, "review_declared_paths": [INSIDE], "rows": [{"id": "C1", "writes": [INSIDE], "writes_under": []}]}
    (record / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    return root


def _call(root: Path, entries) -> dict:
    return rl._handler({"run_id": RUN, "widen_row": entries}, repo_root=root)


def _nothing_written(root: Path) -> None:
    d = rl.run_dir(root, RUN)
    assert run_add_writes.read_widen_row([d]) == []
    assert run_add_writes.read([d]) == []
    assert in_run_widen.widened_paths(d) == []
    assert OUTSIDE not in (root / PLAN_REL).read_text(encoding="utf-8")


def test_widen_row_stamps_the_row_and_records_widen_row_jsonl_only(world: Path) -> None:
    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "repair"}])

    assert reply.get("ok") is True, reply
    assert reply["widen_row"] == [{"chunk": "C1", "path": OUTSIDE, "reason": "repair", "witness": WITNESS}]
    d = rl.run_dir(world, RUN)
    rows = {r["id"]: r for r in rl._plan_rows(world, SIZING_REL)}
    assert OUTSIDE in rows["C1"]["writes"], (reply, (world / PLAN_REL).read_text(encoding="utf-8")[-600:])
    assert OUTSIDE not in rows["C2"]["writes"]
    assert run_add_writes.read_widen_row([d]) == [OUTSIDE]
    assert not (d / run_add_writes.ADD_WRITES_FILE).exists()
    assert run_add_writes.read([d]) == []


def test_a_coded_row_is_admitted(world: Path) -> None:
    plan = world / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("  title: second\n", "  title: second\n  disposition: coded\n"), encoding="utf-8", newline="\n")
    run = rl.read_run(rl.run_dir(world, RUN))

    entries, witness = rl._admit_add_writes(world, RUN, run, [{"chunk": "C2", "path": OUTSIDE, "reason": "r"}], verb="widen_row")

    assert [e["chunk"] for e in entries] == ["C2"] and witness == WITNESS


def test_a_row_without_a_disposition_is_widened_and_the_other_row_is_untouched(world: Path) -> None:
    assert _call(world, [{"chunk": "C2", "path": OUTSIDE, "reason": "r"}]).get("ok") is True
    rows = {r["id"]: r for r in rl._plan_rows(world, SIZING_REL)}
    assert OUTSIDE in rows["C2"]["writes"] and OUTSIDE not in rows["C1"]["writes"]


def test_a_closed_row_is_refused_with_nothing_written(world: Path) -> None:
    plan = world / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("```\n", CLOSED_ROW, 1), encoding="utf-8", newline="\n")
    before = plan.read_text(encoding="utf-8")
    reply = _call(world, [{"chunk": "C3", "path": OUTSIDE, "reason": "r"}])

    assert "closed" in reply["error"] and "C3" in reply["error"], reply
    _nothing_written(world)
    assert plan.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("unresolvable", ["raise", "empty"])
def test_no_widen_row_without_a_witness(world: Path, monkeypatch, unresolvable: str) -> None:
    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom if unresolvable == "raise" else (lambda cwd=None: ""))

    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}])

    assert "widen_row needs a witness" in reply["error"], reply
    _nothing_written(world)


def test_a_path_owned_by_another_live_run_is_refused_with_nothing_written(world: Path, monkeypatch) -> None:
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {p: "warp-other-run" for p in paths})

    reply = _call(world, [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}])

    assert "widen_row refused" in reply["error"] and "owned by live run warp-other-run" in reply["error"], reply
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

    assert "widen_row" in reply["error"], reply
    _nothing_written(world)


def test_widen_row_on_a_run_that_is_not_emitted_is_refused(world: Path) -> None:
    reply = rl._handler(
        {"run_id": "ask-20261209T000000-fffff1", "widen_row": [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}]}, repo_root=world,
    )

    assert "widen_row needs an emitted run" in reply["error"], reply


def test_widen_row_does_not_combine_with_unwiden(world: Path) -> None:
    reply = rl._handler(
        {"run_id": RUN, "unwiden": [{"row": "W1", "reason": "r"}], "widen_row": [{"chunk": "C1", "path": OUTSIDE, "reason": "r"}]},
        repo_root=world,
    )

    assert "unwiden combines" in reply["error"], reply


def test_widen_row_is_a_declared_param_and_an_applied_key() -> None:
    assert "widen_row" in {f.name for f in rl._PARAMS}
    assert "widen_row" in rl._APPLIED_KEYS


@pytest.fixture
def scratch(world: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    from coordinator_core import machine_resolver

    root = (tmp_path / "scratch-root").as_posix()
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: root if key == "paths.scratch_root" else None)
    return root


def _plan_text(root: Path) -> str:
    return (root / PLAN_REL).read_text(encoding="utf-8")


def test_an_external_path_under_scratch_root_replies_scope_receipt_and_leaves_the_plan_alone(world: Path, scratch: str) -> None:
    before = _plan_text(world)
    path = f"{scratch}/probe/x"

    reply = _call(world, [{"chunk": "C1", "path": path, "reason": "probe"}])

    assert reply.get("ok") is True, reply
    got = reply["widen_row"][0]
    assert got["scope"] == "external" and got["receipt"].startswith("ext-") and got["chunk"] == "C1" and got["path"] == path
    d = rl.run_dir(world, RUN)
    import json

    line = json.loads((d / run_add_writes.WIDEN_ROW_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert line["receipt"] == got["receipt"] and line["scope"] == "external"
    assert _plan_text(world) == before
    assert in_run_widen.widened_paths(d) == []


def test_an_external_entry_is_not_owner_checked_against_repo_runs(world: Path, scratch: str, monkeypatch) -> None:
    monkeypatch.setattr(run_owner, "owning_runs", lambda root, paths: {p: "warp-other-run" for p in paths})

    assert _call(world, [{"chunk": "C1", "path": f"{scratch}/a", "reason": "r"}]).get("ok") is True


@pytest.mark.parametrize("suffix", ["", "/../x", "-evil/x"])
def test_an_external_path_outside_or_at_the_root_is_refused_naming_the_key(world: Path, scratch: str, suffix: str) -> None:
    reply = _call(world, [{"chunk": "C1", "path": scratch + suffix, "reason": "r"}])

    assert "paths.scratch_root" in reply["error"], reply
    _nothing_written(world)


def test_an_absolute_path_with_the_key_unset_is_refused_naming_it(world: Path, monkeypatch) -> None:
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: None)

    reply = _call(world, [{"chunk": "C1", "path": "/etc/x", "reason": "r"}])

    assert "paths.scratch_root is unset" in reply["error"], reply
    _nothing_written(world)


def test_an_external_entry_still_needs_an_open_row_and_a_witness(world: Path, scratch: str, monkeypatch) -> None:
    plan = world / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("```\n", CLOSED_ROW, 1), encoding="utf-8", newline="\n")
    closed = _call(world, [{"chunk": "C3", "path": f"{scratch}/a", "reason": "r"}])
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: "")
    unwitnessed = _call(world, [{"chunk": "C1", "path": f"{scratch}/a", "reason": "r"}])

    assert "closed" in closed["error"] and "needs a witness" in unwitnessed["error"]
    assert run_add_writes.read_widen_row([rl.run_dir(world, RUN)]) == []


def test_a_distinct_author_is_recorded_and_replied(world: Path, scratch: str) -> None:
    reply = _call(world, [{"chunk": "C1", "path": f"{scratch}/a", "reason": "r", "author": "coordinator:executor-lite"}])

    assert reply["widen_row"][0]["author"] == "coordinator:executor-lite", reply
    import json

    line = json.loads((rl.run_dir(world, RUN) / run_add_writes.WIDEN_ROW_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert line["author"] == "coordinator:executor-lite"


@pytest.mark.parametrize("judge", ["coordinator:exit-criterion-judge", "coordinator:falsifier-integrity-reviewer"])
def test_an_author_equal_to_a_judge_agent_type_is_refused_with_nothing_written(world: Path, scratch: str, judge: str) -> None:
    reply = _call(world, [{"chunk": "C1", "path": f"{scratch}/a", "reason": "r", "author": judge}])

    assert "judge" in reply["error"] and "C1" in reply["error"], reply
    _nothing_written(world)


def test_an_unstampable_row_is_refused_not_routed_to_a_w_row(world: Path) -> None:
    plan = world / PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("```\n", "- id: C4\n  title: nowrites\n  change_kind: script-edit\n  surface: pkg/c4.py\n  disposition: open\n```\n", 1),
        encoding="utf-8", newline="\n",
    )
    before = plan.read_text(encoding="utf-8")

    reply = _call(world, [{"chunk": "C4", "path": OUTSIDE, "reason": "r"}])

    assert "cannot stamp" in reply["error"] and "C4" in reply["error"], reply
    assert "never dispatches new work" not in reply["error"]
    assert plan.read_text(encoding="utf-8") == before
    assert run_add_writes.read_widen_row([rl.run_dir(world, RUN)]) == []
