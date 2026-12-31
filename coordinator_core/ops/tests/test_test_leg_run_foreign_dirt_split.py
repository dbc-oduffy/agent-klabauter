"""A co-tenant run's uncommitted edits reach the mirror leg's clean export only with the dirty files they pair with, and a split on them is a foreign dependency, never a process error."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_A = "runCoTenantA"
RUN_B = "runCoTenantB"
OWNED = "pkg/tests/test_owned_new.py"
MOD = "pkg/m.py"
PEER_TEST = "pkg/tests/test_m_peer.py"
CLEAN_IMPORTER = "pkg/clean_user.py"
GONE_DEP = "pkg/dep.py"
BASE_MOD = "KEEP = 1\n\n\ndef gone():\n    return 2\n"
PEER_MOD = "KEEP = 1\n\n\ndef added():\n    return 3\n"


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def build_two_co_tenant_repo(root: Path, *, clean_importer: bool = False, mod_imports_dep: bool = False) -> str:
    """A committed tmp repo whose `pkg/m.py` defines `gone`; returns HEAD. `clean_importer` commits
    `pkg/clean_user.py` importing `gone`; `mod_imports_dep` commits `pkg/dep.py`, imported by `m`."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, "pkg/__init__.py", "")
    _put(root, "pkg/tests/__init__.py", "")
    _put(root, MOD, ("from pkg.dep import DEP\n\n" if mod_imports_dep else "") + BASE_MOD)
    if mod_imports_dep:
        _put(root, GONE_DEP, "DEP = 1\n")
    _put(root, PEER_TEST, "from pkg.m import KEEP\n\n\ndef test_peer():\n    assert KEEP == 1\n")
    if clean_importer:
        _put(root, CLEAN_IMPORTER, "from pkg.m import gone\n\nVALUE = gone()\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def peer_dirty_removes_name(root: Path, *, with_paired_test: bool) -> None:
    """Run B's uncommitted edit: `gone` leaves `pkg/m.py`, and its test follows when `with_paired_test`."""
    _put(root, MOD, PEER_MOD)
    if with_paired_test:
        _put(root, PEER_TEST, "from pkg.m import added\n\n\ndef test_peer():\n    assert added() == 3\n")
    _put(root, f"state/warp/{RUN_B}/manifest.json", json.dumps({"review_declared_paths": [MOD, PEER_TEST]}))


@pytest.fixture
def tmp_env(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    return tmp_path


def _leg(root, base, out, writes):
    _put(root, f"state/warp/{RUN_A}/manifest.json", json.dumps({"review_declared_paths": writes}))
    tlr.main(["--repo-root", str(root), "--run-id", RUN_A, "--base-sha", base, "--out", str(out),
              "--touched", OWNED, "--", OWNED])
    return json.loads(out.read_text(encoding="utf-8"))


def test_a_peer_module_travels_only_with_its_paired_dirty_test(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    base = build_two_co_tenant_repo(root)
    monkeypatch.chdir(root)
    peer_dirty_removes_name(root, with_paired_test=True)
    _put(root, OWNED, "from pkg.m import KEEP\n\n\ndef test_owned():\n    assert KEEP == 1\n")

    receipt = _leg(root, base, tmp_env / "o.json", [OWNED])

    assert receipt["tests_run"] >= 1, receipt
    assert ltt.ZERO_RUN_CAUSE_KEY not in receipt, receipt
    assert "foreign_dropped" not in receipt, receipt


def test_a_peer_module_whose_pair_cannot_travel_stays_at_head(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    base = build_two_co_tenant_repo(root, mod_imports_dep=True)
    monkeypatch.chdir(root)
    peer_dirty_removes_name(root, with_paired_test=False)
    _put(root, MOD, "from pkg.dep import DEP\n\n" + PEER_MOD)
    (root / GONE_DEP).unlink()
    _put(root, OWNED, "from pkg.m import KEEP\n\n\ndef test_owned():\n    assert KEEP == 1\n")

    closure = tlr._dirty_closure(root, [OWNED], own=frozenset({OWNED}))

    assert MOD not in closure
    assert MOD in tlr._dirty_closure(root, [OWNED])
    receipt = _leg(root, base, tmp_env / "o.json", [OWNED])
    assert receipt["tests_run"] == 0 and receipt["status_after"] == "fail", receipt
    assert "No module named 'pkg.dep'" in json.dumps(receipt["failing_detail"]), receipt


def test_a_peer_pair_group_past_the_cap_stays_at_head(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    build_two_co_tenant_repo(root)
    monkeypatch.chdir(root)
    peer_dirty_removes_name(root, with_paired_test=True)
    _put(root, OWNED, "from pkg.m import KEEP\n\n\ndef test_owned():\n    assert KEEP == 1\n")
    assert MOD in tlr._dirty_closure(root, [OWNED], own=frozenset({OWNED}))

    monkeypatch.setattr(tlr, "_PAIR_CAP", 1)

    assert MOD not in tlr._dirty_closure(root, [OWNED], own=frozenset({OWNED}))


@pytest.mark.deliberate_wall_clock(reason="the leg starts a pytest of its own; one that hangs must fail here")
def test_a_peer_edit_that_leaves_the_owned_test_importable_drops_nothing(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    base = build_two_co_tenant_repo(root, clean_importer=True)
    monkeypatch.chdir(root)
    peer_dirty_removes_name(root, with_paired_test=True)
    _put(root, OWNED, "from pkg.m import KEEP\n\n\ndef test_owned():\n    assert KEEP == 1\n")

    started = time.monotonic()
    receipt = _leg(root, base, tmp_env / "o.json", [OWNED])
    receipt_elapsed = time.monotonic() - started

    assert receipt["tests_run"] >= 1, receipt
    assert receipt["status"] == "pass" and "foreign_dropped" not in receipt, receipt
    assert receipt.get(ltt.ZERO_RUN_CAUSE_KEY) is None, receipt
    assert receipt_elapsed < 120


def test_a_peer_edit_that_breaks_the_owned_import_stays_red_and_names_the_peer_path(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    base = build_two_co_tenant_repo(root)
    monkeypatch.chdir(root)
    peer_dirty_removes_name(root, with_paired_test=False)
    _put(root, OWNED, "from pkg.m import gone\n\n\ndef test_owned():\n    assert gone() == 2\n")

    receipt = _leg(root, base, tmp_env / "o.json", [OWNED])

    assert receipt["tests_run"] == 0 and receipt["status_after"] == "fail", receipt
    detail = json.dumps(receipt["failing_detail"])
    assert "cannot import name 'gone'" in detail and "m.py" in detail, receipt


def test_an_own_only_break_is_red_and_never_called_foreign(tmp_env, monkeypatch):
    root = tmp_env / "repo"
    base = build_two_co_tenant_repo(root, clean_importer=True)
    monkeypatch.chdir(root)
    _put(root, MOD, PEER_MOD)
    _put(root, OWNED, "from pkg.m import gone\n\n\ndef test_owned():\n    assert gone() == 2\n")

    receipt = _leg(root, base, tmp_env / "o.json", [OWNED, MOD])

    assert receipt["tests_run"] == 0 and receipt["status_after"] == "fail", receipt
    assert receipt[ltt.ZERO_RUN_CAUSE_KEY] != ltt.ZERO_RUN_FOREIGN_DEPENDENCY, receipt
    assert "foreign_split" not in receipt, receipt
