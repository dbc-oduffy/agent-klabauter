"""Live path: a run whose own source edit is unstaged is measured green by the review clean overlay
(`python -m ...clean_overlay_verify`), and a review_blocked halt through `coordinator-invoke dispatch.land_run`
(halted mode, `halted_by`) lands that same own set, so HEAD holds the own source and its test and the test passes at
HEAD; a peer's hunk of a shared file never lands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import run_token, run_write_prints
from coordinator_core.session.record_homes import home_dir
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git as _cgit, _write as _cwrite
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_halt_record import (
    PEER_RUN,
    RUN,
    _chunks,
    _git as _hgit,
    _record,
    _write,
    repo as halt_repo,  # noqa: F401
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ENGINE_ROOT = Path(__file__).resolve().parents[4]
_INVOKE = _ENGINE_ROOT / "coordinator" / "bin" / "coordinator-invoke.py"
_REVIEW_HALT = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["livepkg/tests/test_live_own.py::test_released"]}

_SOURCE = "livepkg/live_own.py"
_TEST = "livepkg/tests/test_live_own.py"
_SHARED = "livepkg/live_shared.py"
_SOURCE_HEAD = "RELEASED = False\n"
_SOURCE_TREE = "RELEASED = True\n"
_TEST_TREE = "from livepkg import live_own\n\n\ndef test_released():\n    assert live_own.RELEASED is True\n"
_SHARED_HEAD = "".join(f"line{i:02d}\n" for i in range(1, 21))
_SHARED_OWN = _SHARED_HEAD.replace("line02\n", "OWN\n")
_SHARED_BOTH = _SHARED_OWN.replace("line18\n", "PEER\n")


def _env(extra: dict | None = None) -> dict:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_ENGINE_ROOT), os.environ.get("PYTHONPATH", "")])}
    env.update(extra or {})
    return env


def _invoke_land_run(root: Path) -> dict:
    """Run `coordinator-invoke dispatch.land_run` (halted mode) as a subprocess against ``root``; the parsed reply."""
    params_file = root.parent / "land-run-params.json"
    params_file.write_text(
        json.dumps({"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: dict(_REVIEW_HALT)}), encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(_INVOKE), "dispatch.land_run", "--params-file", str(params_file), "--repo", str(root)],
        cwd=str(root), capture_output=True, text=True, timeout=300, env=_env(), **no_console_creationflags(),
    )
    assert proc.stdout.strip(), (proc.returncode, proc.stderr)
    reply = json.loads(proc.stdout)
    reply = reply.get("result", reply)
    record = reply.get("record")
    if "committed" not in reply and isinstance(record, str) and (root / record).is_file():
        full = json.loads((root / record).read_text(encoding="utf-8"))
        reply = {**reply, **full.get("result", full)}
    return reply


def _at_head(root: Path, rel: str) -> str | None:
    shown = subprocess.run(
        ["git", "show", f"HEAD:{rel}"], cwd=str(root), capture_output=True, text=True, **no_console_creationflags(),
    )
    return shown.stdout if shown.returncode == 0 else None


def _run_overlay_cli(root: Path, run_id: str, systemp: str, declared: list[str]) -> tuple[subprocess.CompletedProcess, dict]:
    manifest = cov.measured_rev_record_path(root, run_id).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": declared}), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.clean_overlay_verify",
         "--run-id", run_id, "--repo-root", str(root)],
        cwd=str(root), capture_output=True, text=True, timeout=600,
        env=_env({"TMP": systemp, "TEMP": systemp, "TMPDIR": systemp}), **no_console_creationflags(),
    )
    verdict_file = manifest.with_name(cov.VERDICT_FILE)
    assert verdict_file.is_file(), (proc.returncode, proc.stdout, proc.stderr)
    return proc, json.loads(verdict_file.read_text(encoding="utf-8"))


def _test_passes_at_head(root: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    """Export HEAD's own source and test, then run the test there so the result is HEAD's alone."""
    export = tmp_path / "head-export"
    export.mkdir()
    for rel in (_SOURCE, _TEST):
        body = _at_head(root, rel)
        assert body is not None, f"{rel} is absent at HEAD"
        _write(export, rel, body)
    _write(export, "livepkg/__init__.py", "")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", _TEST],
        cwd=str(export), capture_output=True, text=True, timeout=300,
        env=_env({"PYTHONPATH": str(export)}), **no_console_creationflags(),
    )


def _declare_and_edit(root: Path, edits: dict) -> None:
    """HEAD holds each path's old text (when it has one); the run declares every path; the worktree holds the edit, unstaged."""
    _record(root)
    _chunks(root, {"C1": list(edits)})
    for rel, text in edits.items():
        _write(root, rel, text)


def test_an_unstaged_own_source_is_measured_green_by_the_clean_overlay_cli(tmp_path):
    root, _ = _repo(tmp_path)
    _cwrite(root, _SOURCE, _SOURCE_HEAD)
    _cwrite(root, "livepkg/__init__.py", "")
    _cgit(root, "add", "-A")
    _cgit(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tracked")
    _cwrite(root, _SOURCE, _SOURCE_TREE)
    _cwrite(root, _TEST, _TEST_TREE)
    assert _cgit(root, "diff", "--cached", "--name-only").strip() == "", "the own edits must stay unstaged"
    systemp = str(tmp_path / "systemp")

    proc, verdict = _run_overlay_cli(root, "runLiveUnstaged", systemp, [_SOURCE, _TEST])

    assert verdict.get("verdict") == "green", (verdict, proc.stderr)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


def test_a_review_blocked_halt_lands_the_unstaged_own_source_and_test_and_the_test_passes_at_head(halt_repo, tmp_path):
    _write(halt_repo, _SOURCE, _SOURCE_HEAD)
    _write(halt_repo, "livepkg/__init__.py", "")
    _hgit(halt_repo, "add", _SOURCE, "livepkg/__init__.py")
    _hgit(halt_repo, "commit", "-q", "-m", "livepkg")
    _declare_and_edit(halt_repo, {_SOURCE: _SOURCE_TREE, _TEST: _TEST_TREE})
    assert _hgit(halt_repo, "diff", "--cached", "--name-only").strip() == "", "the own edits must stay unstaged"

    out = _invoke_land_run(halt_repo)

    assert out.get("committed") is True, out
    assert _at_head(halt_repo, _SOURCE) == _SOURCE_TREE, "the own source was left out of the halt commit"
    assert _at_head(halt_repo, _TEST) == _TEST_TREE
    proc = _test_passes_at_head(halt_repo, tmp_path)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert (halt_repo / _SOURCE).read_text(encoding="utf-8") == _SOURCE_TREE


def test_a_review_blocked_halt_never_lands_a_peer_hunk_of_a_shared_file(halt_repo):
    _write(halt_repo, _SHARED, _SHARED_HEAD)
    _hgit(halt_repo, "add", _SHARED)
    _hgit(halt_repo, "commit", "-q", "-m", "shared")
    _declare_and_edit(halt_repo, {_SHARED: _SHARED_OWN})
    run_write_prints.record(halt_repo, RUN, [_SHARED])
    _write(halt_repo, _SHARED, _SHARED_BOTH)
    run_token.mint(halt_repo, PEER_RUN, "peer.mjs")
    _write(Path(home_dir(str(halt_repo), "warp")) / PEER_RUN, "manifest.json", json.dumps({"review_declared_paths": [_SHARED]}))

    _invoke_land_run(halt_repo)

    assert _at_head(halt_repo, _SHARED) in (_SHARED_HEAD, _SHARED_OWN), "a peer's hunk landed with the run's"
    assert (halt_repo / _SHARED).read_text(encoding="utf-8") == _SHARED_BOTH
