"""workflow.revise `test_targets`: a witnessed, validated lever that supplies scoped tests to a run's next verify.

Each case drives `requirements_ledger._handler` (the `workflow.revise` op). A supplied target lands in the run's
`test_targets.jsonl` and merges into the manifest targets a stage builds; a refusal writes nothing and adds no write.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import in_run_widen, run_add_writes, run_test_targets
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags

RUN = "ask-20261209T000000-abc123"
SIZING_REL = "state/sizings/2026-12-09-test-targets.yaml"
PLAN_REL = "docs/plans/2026-12-09-test-targets.md"
INSIDE = "pkg/inside.py"
TEST = "pkg/tests/test_inside.py"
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
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )


@pytest.fixture(autouse=True)
def _witnessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_core, "resolve_session_id", lambda cwd=None: WITNESS)


@pytest.fixture
def world(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for rel in (INSIDE, TEST):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("V = 1\n", encoding="utf-8", newline="\n")
    (root / PLAN_REL).parent.mkdir(parents=True)
    (root / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    (root / SIZING_REL).parent.mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}], "plan": PLAN_REL,
    }
    (root / SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING_REL, ask_text="a raw ask")
    return root


def _call(root: Path, targets, run_id: str = RUN) -> dict:
    return rl._handler({"run_id": run_id, "test_targets": targets}, repo_root=root)


def _nothing_written(root: Path) -> None:
    d = rl.run_dir(root, RUN)
    assert run_test_targets.read([d]) == []
    assert not (d / run_test_targets.TEST_TARGETS_FILE).exists()


def test_a_supplied_target_is_witnessed_recorded_and_merged_into_the_stage_targets(world: Path) -> None:
    reply = _call(world, [TEST])

    assert reply.get("ok") is True, reply
    assert reply["test_targets"] == [{"path": TEST, "witness": WITNESS}]
    d = rl.run_dir(world, RUN)
    line = json.loads((d / run_test_targets.TEST_TARGETS_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert line["path"] == TEST and line["witness"] == WITNESS
    assert run_test_targets.merge((), [d]) == (TEST,)
    assert run_test_targets.merge(("pkg/tests/other.py", TEST), [d]) == ("pkg/tests/other.py", TEST)


def test_the_lever_adds_no_write_to_the_footprint(world: Path) -> None:
    _call(world, [TEST])

    d = rl.run_dir(world, RUN)
    assert run_add_writes.read([d]) == []
    assert in_run_widen.widened_paths(d) == []
    assert TEST not in (world / PLAN_REL).read_text(encoding="utf-8")


@pytest.mark.parametrize("bad", ["pkg/tests/test_absent.py", "/abs/test_x.py", "../outside/test_x.py", "", 7, "pkg/inside.py"])
def test_an_absent_or_unclean_path_is_refused_with_nothing_written(world: Path, bad) -> None:
    reply = _call(world, [bad])

    assert "test_targets" in reply["error"], reply
    _nothing_written(world)


def test_a_node_id_suffix_is_kept_when_the_file_exists(world: Path) -> None:
    reply = _call(world, [TEST + "::test_one"])

    assert reply.get("ok") is True, reply
    assert reply["test_targets"][0]["path"] == TEST + "::test_one"


@pytest.mark.parametrize("unresolvable", ["raise", "empty"])
def test_there_is_no_supply_without_a_witness(world: Path, monkeypatch, unresolvable: str) -> None:
    def boom(cwd=None):
        raise RuntimeError("no session")

    monkeypatch.setattr(session_core, "resolve_session_id", boom if unresolvable == "raise" else (lambda cwd=None: ""))

    reply = _call(world, [TEST])

    assert "witness" in reply["error"], reply
    _nothing_written(world)


def test_more_entries_than_the_cap_is_refused_with_nothing_written(world: Path) -> None:
    reply = _call(world, [TEST] * (run_test_targets.MAX_ENTRIES + 1))

    assert "cap" in reply["error"], reply
    _nothing_written(world)


def test_test_targets_on_a_run_that_is_not_emitted_is_refused(world: Path) -> None:
    reply = _call(world, [TEST], run_id="ask-20261209T000000-fffff0")

    assert "error" in reply, reply
