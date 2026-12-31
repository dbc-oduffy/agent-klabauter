"""An own untracked new module recorded in the run's own delta resolves in the overlay import check; absent everywhere it still raises."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_write_set
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261121T100000-aaaaaa"
NEW = "pkg/newmod.py"
USER = "pkg/user.py"
GOOD = "def needed():\n    return 1\n"
STALE = "def other():\n    return 1\n"


def _git(root, *args, stdin=None):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, input=stdin, **no_console_creationflags(),
    ).stdout.strip()


def _record(root, rel, text):
    blob = _git(root, "hash-object", "-w", "--stdin", stdin=text)
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / WITHHELD_OWN_DELTA_FILE).write_text(json.dumps({"paths": {rel: {"blob": blob}}}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / USER).write_text("VALUE = 0\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    (root / USER).write_text("from pkg.newmod import needed\n\nVALUE = needed()\n", encoding="utf-8")
    monkeypatch.setattr(run_write_set, "run_write_set_full", lambda *_a, **_k: ((NEW, USER), {}))
    return root


def test_a_tree_copy_lacking_the_name_and_no_record_raises_own_delta_missing(repo):
    (repo / NEW).write_text(STALE, encoding="utf-8")
    with pytest.raises(cov.OwnDeltaMissing) as info:
        cov._check_overlay_imports(repo, [USER], run_id=RUN)
    assert (info.value.run_id, info.value.path) == (RUN, NEW)


def test_a_tree_copy_and_a_record_both_lacking_the_name_still_raise(repo):
    (repo / NEW).write_text(STALE, encoding="utf-8")
    _record(repo, NEW, STALE)
    with pytest.raises(cov.OwnDeltaMissing):
        cov._check_overlay_imports(repo, [USER], run_id=RUN)


def test_a_tree_copy_lacking_the_name_resolves_from_the_recorded_own_delta(repo):
    (repo / NEW).write_text(STALE, encoding="utf-8")
    _record(repo, NEW, GOOD)
    cov._check_overlay_imports(repo, [USER], run_id=RUN)


def test_an_override_for_the_module_wins_over_the_record(repo):
    _record(repo, NEW, STALE)
    cov._check_overlay_imports(repo, [USER], run_id=RUN, overrides={NEW: GOOD.encode()})


def test_the_tree_copy_resolves_without_a_record(repo):
    (repo / NEW).write_text(GOOD, encoding="utf-8")
    cov._check_overlay_imports(repo, [USER], run_id=RUN)


def test_a_recorded_module_outside_the_run_write_set_still_halts_co_tenant(repo, monkeypatch):
    monkeypatch.setattr(run_write_set, "run_write_set_full", lambda *_a, **_k: ((USER,), {}))
    (repo / NEW).write_text(STALE, encoding="utf-8")
    _record(repo, NEW, GOOD)
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(repo, [USER], run_id=RUN)
