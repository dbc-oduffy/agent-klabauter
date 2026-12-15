"""Live path: a review_blocked halt through `coordinator-invoke dispatch.terminal_commit` never leaves HEAD holding a run's
test without its run-owned source, and the review clean overlay (`python -m ...clean_overlay_verify`) measures the
test with the run's own staged source."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.tests import test_halted_record_commit_test_source_pairing as pairing
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git as _cgit, _write as _cwrite
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import RUN, _git, _write_record, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit import own_hunk_candidate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ENGINE_ROOT = Path(__file__).resolve().parents[4]
_INVOKE = _ENGINE_ROOT / "coordinator" / "bin" / "coordinator-invoke.py"
_REVIEW_HALT = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_x.py::test_x"]}


def _env(extra: dict | None = None) -> dict:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_ENGINE_ROOT), os.environ.get("PYTHONPATH", "")])}
    env.update(extra or {})
    return env


def _invoke_terminal_commit(root: Path, params: dict) -> dict:
    """Run `coordinator-invoke dispatch.terminal_commit` as a subprocess against ``root``; the parsed reply."""
    params_file = root.parent / "terminal-commit-params.json"
    params_file.write_text(json.dumps(params), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(_INVOKE), "dispatch.terminal_commit", "--params-file", str(params_file), "--repo", str(root)],
        cwd=str(root), capture_output=True, text=True, timeout=300, env=_env(), **no_console_creationflags(),
    )
    assert proc.stdout.strip(), (proc.returncode, proc.stderr)
    reply = json.loads(proc.stdout)
    reply = reply.get("result", reply)
    record = reply.get("record")
    if "withheld" not in reply and isinstance(record, str) and (root / record).is_file():
        full = json.loads((root / record).read_text(encoding="utf-8"))
        reply = {**reply, **full.get("result", full)}
    return reply


def _at_head(root: Path, rel: str) -> str | None:
    shown = subprocess.run(
        ["git", "show", f"HEAD:{rel}"], cwd=str(root), capture_output=True, text=True, **no_console_creationflags(),
    )
    return shown.stdout if shown.returncode == 0 else None


def test_a_review_blocked_halt_never_leaves_head_holding_the_test_without_its_source(repo):
    pairing._halted_run(repo)
    _write_record(repo, RUN)
    head_before = {rel: _at_head(repo, rel) for rel in (pairing.SOURCE, pairing.PAIRED)}

    out = _invoke_terminal_commit(repo, {"run_id": RUN, HALTED_RECORD_PARAM: pairing_halt()})

    assert out["withheld"][pairing.PAIRED] == own_hunk_candidate.TEST_OF_WITHHELD_REASON, out
    assert out["withheld"][pairing.SOURCE]
    test_at_head = _at_head(repo, pairing.PAIRED)
    source_at_head = _at_head(repo, pairing.SOURCE)
    assert test_at_head == head_before[pairing.PAIRED], "the test landed while its own source is withheld"
    assert source_at_head == head_before[pairing.SOURCE]
    assert "fresh" not in (source_at_head or "") and "fresh" not in (test_at_head or "")
    assert (repo / pairing.PAIRED).read_text(encoding="utf-8") == pairing.PAIRED_TREE
    assert (repo / pairing.SOURCE).read_text(encoding="utf-8") == pairing.SOURCE_TREE


def test_through_the_live_op_only_the_importer_is_paired_out_and_the_unrelated_test_lands(repo):
    pairing._halted_run(repo)
    _write_record(repo, RUN)

    out = _invoke_terminal_commit(repo, {"run_id": RUN, HALTED_RECORD_PARAM: pairing_halt()})

    assert out["withheld"][pairing.PAIRED] == own_hunk_candidate.TEST_OF_WITHHELD_REASON
    assert out["withheld"].get(pairing.LONE) != own_hunk_candidate.TEST_OF_WITHHELD_REASON
    assert (repo / pairing.LONE).read_text(encoding="utf-8") == pairing.LONE_TREE


def pairing_halt() -> dict:
    """The halted-by record a review_blocked digest feeds `dispatch.terminal_commit`."""
    return dict(_REVIEW_HALT)


_OVERLAY_RUN = "runLiveOverlay"
_OVERLAY_SOURCE = "t/live_mod.py"
_OVERLAY_TEST = "t/test_live_mod_released.py"
_OVERLAY_TEST_SRC = "from live_mod import RELEASED\n\n\ndef test_released():\n    assert RELEASED is True\n"


def test_the_clean_overlay_cli_measures_the_own_test_with_the_own_staged_source(tmp_path):
    root, _ = _repo(tmp_path)
    _cwrite(root, _OVERLAY_SOURCE, "RELEASED = False\n")
    _cgit(root, "add", "-A")
    _cgit(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    _cwrite(root, _OVERLAY_SOURCE, "RELEASED = True\n")
    _cwrite(root, _OVERLAY_TEST, _OVERLAY_TEST_SRC)
    _cgit(root, "add", "--", _OVERLAY_SOURCE, _OVERLAY_TEST)
    manifest = cov.measured_rev_record_path(root, _OVERLAY_RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": [_OVERLAY_SOURCE, _OVERLAY_TEST]}), encoding="utf-8")
    systemp = str(tmp_path / "systemp")

    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.clean_overlay_verify",
         "--run-id", _OVERLAY_RUN, "--repo-root", str(root)],
        cwd=str(root), capture_output=True, text=True, timeout=600,
        env=_env({"TMP": systemp, "TEMP": systemp, "TMPDIR": systemp}), **no_console_creationflags(),
    )

    verdict_file = manifest.with_name(cov.VERDICT_FILE)
    assert verdict_file.is_file(), (proc.returncode, proc.stdout, proc.stderr)
    verdict = json.loads(verdict_file.read_text(encoding="utf-8"))
    assert verdict.get("verdict") == "green", (verdict, proc.stderr)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
