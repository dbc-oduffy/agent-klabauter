"""The export runs in the working tree, so it reads a co-tenant's file and parks nothing; a run resumed under its own id (marker `resumed`, fresh token) still owns that file for co-tenant attribution."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token, stage_wait
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

WAITER = "ask-20261121T100000-aaaaaa"
OWNER = "ask-20261121T101000-bbbbbb"
PEER = "pkg/peer.py"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _write(root, "pkg/__init__.py", "")
    _write(root, PEER, "def old():\n    return 1\n")
    _write(root, "pkg/mine.py", "VALUE = 0\n")
    _write(root, "tests/test_mine.py", "from pkg import mine\n\n\ndef test_mine():\n    assert mine.VALUE == 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _write(root, PEER, "def old():\n    return 1\n\n\ndef peer_only():\n    return 2\n")
    _write(root, "pkg/mine.py", "from pkg.peer import peer_only\n\nVALUE = peer_only() - 1\n")
    manifest = cov.measured_rev_record_path(root, WAITER).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": ["pkg/mine.py"]}), encoding="utf-8")
    return root


def _owner(root, status, *, token=True):
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    if token:
        run_token.mint(root, OWNER, "o.mjs", marker=True, session_id="owner-sess")
    staged = cov.measured_rev_record_path(root, OWNER).with_name("manifest.json")
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(json.dumps({"rows": [{"writes": [PEER]}]}), encoding="utf-8")
    run_dir = root / "state" / "warp" / OWNER
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def _export(root):
    return cov.main([
        "--export-run", "--run-id", WAITER, "--repo-root", str(root), "--", sys.executable, "-m", "pytest", "-q", "tests/test_mine.py",
    ])


def _refusals(capsys) -> list:
    return [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("co_tenant_dependency: ")]


_NEEDS_PEER_SYMBOL = SimpleNamespace(
    importer="pkg/mine.py", peer=PEER, symbol="peer_only", module="pkg.peer", missing="symbol"
)


def test_a_resumed_run_with_a_live_token_holding_the_file_parks_the_export(tmp_path, capsys):
    root = _repo(tmp_path)
    _owner(root, "resumed")

    assert _export(root) == 0
    assert _refusals(capsys) == [] and stage_wait.read(root, WAITER) is None

    line = co_tenant_owner.resolve(root, WAITER, _NEEDS_PEER_SYMBOL)
    assert line["parked"] == "co-tenant-wait" and line["owner"] == OWNER and "cause" not in line
    assert stage_wait.read(root, WAITER)["blockers"] == [OWNER]


def test_a_resumed_run_whose_token_is_gone_still_yields_the_typed_cause(tmp_path, capsys):
    root = _repo(tmp_path)
    _owner(root, "resumed", token=False)

    assert _export(root) == 0
    assert _refusals(capsys) == []

    line = co_tenant_owner.resolve(root, WAITER, _NEEDS_PEER_SYMBOL)
    assert line["cause"] == "co_tenant_dependency" and line["owner"] is None
    assert stage_wait.read(root, WAITER) is None


def test_a_halted_run_with_a_live_token_is_not_an_owner(tmp_path):
    root = _repo(tmp_path)
    _owner(root, "halted")

    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER)["run_id"] is None
