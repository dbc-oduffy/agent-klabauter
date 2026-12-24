"""Verify runs in the working tree, so an untracked file a live sibling run holds is read, never parked on."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner
from coordinator_core.ops.dispatch_emit import live_run_index, run_token, stage_wait
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

WAITER = "ask-20261121T100000-aaaaaa"
OWNER = "ask-20261121T101000-bbbbbb"
UNTRACKED = "pkg/model-tiers.json"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _git(root, *args):
    out = git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return out.stdout.strip()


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
    _write(
        root, "tests/test_tiers.py",
        "from pathlib import Path\n\n\ndef test_tiers():\n"
        f"    assert Path(__file__).resolve().parents[1].joinpath('{UNTRACKED}').read_text() == 'ok'\n",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _write(root, UNTRACKED, "ok")
    manifest = cov.measured_rev_record_path(root, WAITER).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": ["tests/test_tiers.py"]}), encoding="utf-8")
    return root


def _verify(root):
    return cov.verify(root, WAITER, _git(root, "rev-parse", "HEAD"), ["tests/test_tiers.py"], touched=["tests/test_tiers.py"])


def _live_owner(root, path=UNTRACKED):
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    run_token.mint(root, OWNER, "o.mjs", marker=True, session_id="owner-sess")
    live_run_index.stage(root, OWNER, [path], time.time())


def test_untracked_file_held_by_a_live_sibling_is_read_and_parks_nothing(tmp_path):
    root = _repo(tmp_path)
    _live_owner(root)

    verdict = _verify(root)

    assert verdict.verdict == "green", verdict
    assert verdict.cause != "co-tenant-wait"
    assert stage_wait.read(root, WAITER) is None


def test_the_park_is_released_when_the_owner_token_is_consumed(tmp_path):
    root = _repo(tmp_path)
    _live_owner(root)
    exc = SimpleNamespace(importer="tests/test_tiers.py", peer=UNTRACKED, symbol="tiers", module="pkg.tiers", missing="module")
    assert co_tenant_owner.resolve(root, WAITER, exc)["parked"] == "co-tenant-wait"
    assert stage_wait.read(root, WAITER)["blockers"] == [OWNER]

    run_token.consume(root, OWNER)

    assert OWNER not in (stage_wait.read(root, WAITER) or {}).get("blockers", [])


def test_untracked_file_no_live_run_holds_is_read_and_parks_nothing(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")

    verdict = _verify(root)

    assert verdict.verdict == "green", verdict
    assert stage_wait.read(root, WAITER) is None


def test_a_missing_file_absent_from_the_live_tree_is_not_attributed(tmp_path):
    root = _repo(tmp_path)
    _live_owner(root)
    (root / UNTRACKED).unlink()

    verdict = _verify(root)

    assert verdict.verdict == "red" and verdict.cause != "co-tenant-wait"
    assert stage_wait.read(root, WAITER) is None
