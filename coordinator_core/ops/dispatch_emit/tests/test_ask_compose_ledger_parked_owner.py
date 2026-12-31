"""The composed `_ledgerBlocking` accepts a `withheld_by` naming a park_rows-held row and still blocks an unheld one."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, run_park_rows
from coordinator_core.ops.dispatch_emit.ask_compose import _parked_row_ids
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir


def _gate_js() -> str:
    """The `_ledgerBlocking` arrow as the compose source emits it, rebuilt from its string-literal lines."""
    lines = Path(ask_compose.__file__).read_text(encoding="utf-8").splitlines()
    start = next(n for n, line in enumerate(lines) if "const _ledgerBlocking = " in line)
    parts: list[str] = []
    for line in lines[start:]:
        literal = line.strip().removesuffix(")").strip() if line.strip().endswith('    });")') else line.strip()
        text = eval(literal, vars(ask_compose))  # noqa: S307 -- one string literal of our own source; an f-string names a module constant
        parts.append(text)
        if text.endswith("    });"):
            break
    return "".join(parts)


def _park(repo: Path, run_id: str, row: str) -> None:
    d = record_dir(repo, run_id)
    d.mkdir(parents=True, exist_ok=True)
    run_park_rows.record(d, [{"row": row, "reason": "held for a qualified build"}], "2026-12-16T00:00:00Z")


def test_parked_ids_read_from_the_run_chain(tmp_path: Path) -> None:
    _park(tmp_path, "run-1", "C1")
    assert _parked_row_ids(str(tmp_path), "run-1") == ["C1"]
    assert _parked_row_ids(str(tmp_path), "run-other") == []


def test_unreadable_repo_derives_no_parked_rows() -> None:
    assert _parked_row_ids("REPO-THAT-DOES-NOT-EXIST", "run-1") == []


def test_gate_source_tests_the_parked_ids_beside_gated_and_recovery_owners() -> None:
    js = _gate_js()
    assert "_parkedRows.includes(i.withheld_by)" in js
    assert "_recoveryWithheld.includes(i.withheld_by)" in js
    assert "(_manifest?.gated ?? [])" in js
    src = Path(ask_compose.__file__).read_text(encoding="utf-8")
    assert "const _parkedRows = {json.dumps(_parked_row_ids(repo_root, run_id))};" in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_gate_does_not_block_a_parked_owner_but_blocks_an_unheld_one() -> None:
    harness = (
        "const _manifest = {gated: []}; const _recoveryWithheld = []; const _parkedRows = ['C1'];\n"
        "const _emContextIds = []; const _sandboxDischarge = {}; const _postCommitActs = [];\n"
        f"{_gate_js()}\n"
        "const items = [{id: 'R1', status: 'not_met', withheld_by: 'C1'},"
        " {id: 'R2', status: 'not_met', withheld_by: 'C9'}, {id: 'R3', status: 'not_met'}];\n"
        "console.log(JSON.stringify(_ledgerBlocking({items}).map((i) => i.id)));\n"
    )
    out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip()) == ["R2", "R3"]
