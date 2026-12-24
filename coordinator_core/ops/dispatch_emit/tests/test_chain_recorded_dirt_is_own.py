"""Dirt a resumed run finds at its stage is its own when its chain recorded exactly those bytes, and foreign otherwise."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_stage, halted_record_commit, hunk_provenance, own_edit_journal, run_write_prints, stage_dirt_snapshot, write_baseline,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_refire_union import _gates  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_undeclared_and_created_files_land_only_with_proof import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PARENT = "ask-20261220T000000-a55a28"
LAUNCHER = "pkg/launcher.py"
BASE = "".join(f"# launch {i}\n" for i in range(1, 9))
PARENTS = BASE.replace("# launch 3\n", "# parent three\n")


def _chain(root: Path, record: str) -> str:
    """HEAD holds LAUNCHER; the parent left `PARENTS` in the tree, known to its records as `record` says; the child
    RUN then staged over it and marked it foreign, as an engine before this change did."""
    prod._write(root, LAUNCHER, BASE)
    prod._git(["add", "pkg"], root)
    prod._git(["commit", "-q", "-m", "pkg"], root)
    prod._record_dir(root)
    parent = record_dir(root, PARENT)
    text = PARENTS + ("# HAND\n" if record == "hand-line-since" else "")
    prod._author(root, LAUNCHER, text)
    blob = prod._git(["hash-object", "-w", LAUNCHER], root).strip()
    prod._write(root, f"{RECORD_DIR_ROOT}/{PARENT}/run.json", json.dumps({"run_id": PARENT}))
    if record in ("edit", "hand-line-since"):
        own_edit_journal.append(parent, LAUNCHER, "edit", "# launch 3\n", "# parent three\n", agent_id="codex")
    elif record == "write":
        own_edit_journal.append(parent, LAUNCHER, "write", "", PARENTS, agent_id="codex")
    elif record == "withheld":
        prod._write(root, f"{RECORD_DIR_ROOT}/{PARENT}/withheld-own-delta.json", json.dumps({"paths": {LAUNCHER: {"blob": blob}}}))
    elif record == "print":
        run_write_prints.record(root, PARENT, [LAUNCHER])
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({"run_id": RUN, "resumed_from": PARENT}))
    _stage(root, LAUNCHER)
    manifest = record_dir(root, RUN) / "manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["write_baseline"] = doc["foreign_at_baseline"] = {LAUNCHER: blob}
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    stage_dirt_snapshot.write_snapshot(root, record_dir(root, RUN))
    return blob


@pytest.mark.parametrize("record, own", [
    ("edit", True), ("write", True), ("withheld", True), ("print", False), ("hand-line-since", False), ("none", False),
])
def test_every_reader_at_resume_asks_the_chains_records(repo: Path, record: str, own: bool) -> None:  # noqa: F811
    blob = _chain(repo, record)
    home, found = record_dir(repo, RUN), {LAUNCHER: blob}

    assert (LAUNCHER in write_baseline.predecessor_wrote(repo, home, found)) is own
    assert (LAUNCHER not in ask_stage._stage_foreign_at_baseline(repo, home, found)) is own
    with hunk_provenance.invariants_scope(repo, RUN):
        assert (LAUNCHER not in hunk_provenance._inv(repo, RUN).foreign_at_baseline()) is own
    kept_back = halted_record_commit._unowned_staged(repo, f"{RECORD_DIR_ROOT}/{RUN}", {}, [LAUNCHER], {})
    assert (LAUNCHER not in kept_back) is own


def test_a_child_that_changes_nothing_lands_its_parents_recorded_lines(repo: Path) -> None:  # noqa: F811
    _chain(repo, "edit")

    out = prod._land(repo)

    assert out["committed"] is True, out
    assert prod._git(["show", f"HEAD:{LAUNCHER}"], repo) == PARENTS


def test_a_child_never_lands_a_line_typed_over_its_parents(repo: Path) -> None:  # noqa: F811
    _chain(repo, "hand-line-since")

    prod._land(repo)

    assert "HAND" not in prod._git(["show", f"HEAD:{LAUNCHER}"], repo)
