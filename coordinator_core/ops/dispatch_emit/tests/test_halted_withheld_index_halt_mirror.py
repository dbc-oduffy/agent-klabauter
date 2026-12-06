"""A halt that stamps run_artifacts.withheld on its marker mirrors it into halted_withheld_index, sentinel present."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index as idx, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SHARED = "src/shared.py"
SIZING = "state/sizings/2026-12/halt-mirror.yaml"


def _text(edits: dict) -> str:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11))


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _halt_with_peer_hunk(root) -> None:
    """A halted run whose land-only product path holds a peer hunk, so the halt commit withholds it."""
    _write(root, SHARED, _text({}))
    _git(["add", SHARED], root)
    _git(["commit", "-q", "-m", "shared"], root)
    _write(root, SHARED, _text({2: "PEER"}))
    blob = _git(["hash-object", "-w", SHARED], root).strip()
    _write(root, SHARED, _text({2: "PEER", 8: "OWN"}))
    record = root / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="co_tenant_cycle", sizing_rel=SIZING)
    marker = json.loads((record / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker["run_artifacts"] = {"withheld": {SHARED: "halt-record-only"}}
    (record / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps({"rows": [], "write_baseline": {SHARED: blob}}))


def test_a_halt_commit_that_withholds_a_path_indexes_the_run(repo) -> None:
    (repo / RECORD_DIR_ROOT).mkdir(parents=True)
    idx.rebuild(repo)
    assert (repo / idx.INDEX_DIR / idx.SENTINEL).exists()
    _halt_with_peer_hunk(repo)

    out = terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=repo / ".git")

    assert SHARED in out["withheld"]
    assert idx.entries(repo)[RUN].paths == (SHARED,)
    assert idx.withheld_by_path(repo) == {SHARED: RUN}


def test_a_marker_rewrite_that_changes_the_withheld_set_reaches_the_index(repo) -> None:
    (repo / RECORD_DIR_ROOT).mkdir(parents=True)
    idx.rebuild(repo)
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="co_tenant_cycle", sizing_rel=SIZING)
    marker = halted_run._read(record)
    withheld = {"a.py": "run-dirt-uncommitted", "b.py": "evicted-parked"}

    halted_run._write(record, {**marker, halted_run.HALT_RUN_ARTIFACTS_FIELD: {"withheld": withheld}})

    assert idx.entries(repo)[RUN].paths == ("a.py", "b.py")
    halted_run._write(record, {**marker, halted_run.HALT_RUN_ARTIFACTS_FIELD: {"withheld": {"b.py": "evicted-parked"}}})
    assert idx.entries(repo)[RUN].paths == ("b.py",)


def test_a_failed_index_mirror_is_reported_on_stderr_and_never_fails_the_marker(repo, monkeypatch, capsys) -> None:
    (repo / RECORD_DIR_ROOT).mkdir(parents=True)
    idx.rebuild(repo)
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="co_tenant_cycle", sizing_rel=SIZING)

    def boom(*_a, **_k):
        raise OSError("index volume gone")

    monkeypatch.setattr(idx, "add_run", boom)

    assert halted_run.record_withheld(record, {"a.py": "x"}) is True

    assert "index volume gone" in capsys.readouterr().err
    assert halted_run.halted_withheld(record) == {"a.py": "x"}
