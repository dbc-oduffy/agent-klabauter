"""A halted run's record commit through the script path (land_run_halt) never stages product: a run-owned
product file dirty in the tree, even one whose bytes equal a blob the run recorded, stays uncommitted."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run_halt
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.conftest import records_only_halt
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _git,
    _landed,
    _marker_script,
    _status,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN = "pkg/own.py"
HEAD_TEXT = "def old():\n    return 0\n"
TREE_TEXT = HEAD_TEXT + "\n\ndef fresh():\n    return 1\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _land(repo: Path) -> dict:
    params = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: LEDGER, **PASSING}
    return land_run_halt.land(repo, repo / ".git", params)


def test_a_re_halt_never_lands_a_run_owned_product_the_first_halt_recorded(repo):
    # The cross-box record files are tracked in a real repo: only .coordinator-local/ is excluded here.
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    _write(repo, OWN, HEAD_TEXT)
    _git(["add", OWN], repo)
    _git(["commit", "-q", "-m", "own"], repo)
    baseline = _git(["hash-object", "-w", OWN], repo).strip()
    _write_record(repo, RUN)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(repo, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": {OWN: baseline}}))
    _write(repo, OWN, TREE_TEXT)
    blob = _git(["hash-object", OWN], repo).strip()
    _write(repo, f"{record}/{WITHHELD_OWN_DELTA_FILE}", json.dumps({"paths": {OWN: {"blob": blob}}}))
    _marker_script(repo, [("C1", [OWN])], {"C1": "DONE: C1\n"})

    first = _land(repo)
    assert OWN not in set(_landed(repo, first, "--name-only")), first
    (repo / record / "halted.json").write_text(json.dumps({"halted": "ledger-check", "again": True}), encoding="utf-8")
    out = _land(repo)

    sha = records_only_halt(out, OWN)
    names = set(_landed(repo, {"sha": sha}, "--name-only"))
    assert names and all(n.startswith(record + "/") or n.startswith("state/") for n in names), names
    assert OWN not in names, names
    assert OWN in out["withheld"], out
    assert OWN not in out["run_artifacts"]["landed"], out["run_artifacts"]
    assert (repo / OWN).read_text(encoding="utf-8") == TREE_TEXT
    assert _status(repo)[OWN] == " M"
    assert _git(["show", f"HEAD:{OWN}"], repo) == HEAD_TEXT
    assert _git(["diff", "--cached", "--name-only"], repo) == ""
