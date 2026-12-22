"""scout_carry resolves a halted run's executing fire and index digest, and writes the carry record under the new run's record dir."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops import research_rerun_emit_op as rerun_op
from coordinator_core.ops.dispatch_emit import scout_carry
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

pytestmark = pytest.mark.complete

SOURCE = "pipeline-research-20261220T071700-d4f8a9"
EXEC_FIRE = "72c01ea1e17a43bcbcde1d5a24997f0e"
EMIT_FIRE = "5a8dc7b25e024ddf979b37ae820e4643"
INDEX = b'{"agent":"scout-1"}\n{"agent":"scout-2"}\n'


def _run(root: Path, run_id: str, *, halted: bool = True) -> None:
    base = root / RUN_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{run_id}.workflow.mjs").write_text("// script\n", encoding="utf-8")
    (base / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    if halted:
        (base / run_id).mkdir(exist_ok=True)
        (base / run_id / "halted.md").write_text("halt\n", encoding="utf-8")


def _fire(registry: Path, fire: str, script: str, mtime: float, *, index: bytes | None) -> None:
    artifact = registry / "headless" / fire
    (artifact / "agents").mkdir(parents=True, exist_ok=True)
    if index is not None:
        (artifact / "agents" / "transcript-index.jsonl").write_bytes(index)
    record = registry / f"{fire}.json"
    record.write_text(
        json.dumps({"fire_id": fire, "script_path": f"/x/{RUN_DIR_ROOT}/{script}", "artifact_dir": str(artifact)}),
        encoding="utf-8",
    )
    os.utime(record, (mtime, mtime))


@pytest.fixture
def registry(tmp_path: Path, monkeypatch) -> Path:
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(rerun_op, "_fire_registry", lambda _root: reg)
    return reg


def test_record_names_source_run_executing_fire_and_index_digest(tmp_path: Path, registry: Path) -> None:
    _run(tmp_path, SOURCE)
    _fire(registry, EXEC_FIRE, f"{SOURCE}.workflow.mjs", 1000, index=INDEX)
    _fire(registry, EMIT_FIRE, "ask-20261220T071623-9ac7ac.workflow.mjs", 2000, index=b"other\n")

    record = scout_carry.resolve(tmp_path, f"{RUN_DIR_ROOT}/{SOURCE}")

    assert record == {
        "source_run_id": SOURCE, "fire": EXEC_FIRE,
        "inventory_digest": "sha256:" + hashlib.sha256(INDEX).hexdigest(),
    }


def test_unresolvable_fire_yields_null_fire_and_reason(tmp_path: Path, registry: Path) -> None:
    _run(tmp_path, SOURCE)
    _fire(registry, EMIT_FIRE, "ask-20261220T071623-9ac7ac.workflow.mjs", 2000, index=INDEX)

    record = scout_carry.resolve(tmp_path, f"{RUN_DIR_ROOT}/{SOURCE}")

    assert record["source_run_id"] == SOURCE and record["fire"] is None and record["inventory_digest"] is None
    assert SOURCE in record["fire_unresolved"]


def test_fire_without_index_is_unresolved_not_invented(tmp_path: Path, registry: Path) -> None:
    _run(tmp_path, SOURCE)
    _fire(registry, EXEC_FIRE, f"{SOURCE}.workflow.mjs", 1000, index=None)

    record = scout_carry.resolve(tmp_path, f"{RUN_DIR_ROOT}/{SOURCE}")

    assert record["fire"] is None and record["inventory_digest"] is None and "transcript-index.jsonl" in record["fire_unresolved"]


def test_a_source_that_is_neither_halted_nor_held_is_refused(tmp_path: Path, registry: Path) -> None:
    _run(tmp_path, SOURCE, halted=False)
    with pytest.raises(ValueError, match="neither halted nor held"):
        scout_carry.resolve(tmp_path, f"{RUN_DIR_ROOT}/{SOURCE}")
    with pytest.raises(ValueError, match="not an emitted"):
        scout_carry.resolve(tmp_path, f"{RUN_DIR_ROOT}/pipeline-research-20261220T000000-000000")


def test_write_lands_the_record_under_the_new_runs_record_dir(tmp_path: Path) -> None:
    record = {"source_run_id": SOURCE, "fire": EXEC_FIRE, "inventory_digest": "sha256:ab"}
    path = scout_carry.write(tmp_path, "pipeline-research-20261222T000000-aaaaaa", record)

    assert path == tmp_path / RECORD_DIR_ROOT / "pipeline-research-20261222T000000-aaaaaa" / "scout-carry.json"
    assert json.loads(path.read_text(encoding="utf-8")) == record
    assert not list(path.parent.glob("*.tmp"))
