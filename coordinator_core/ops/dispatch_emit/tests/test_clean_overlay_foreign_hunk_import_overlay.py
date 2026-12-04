"""The dirty-import check reads a declared file's imports from the run's override bytes, not the worktree: a foreign hunk left in the tree is no dependency, the run's own missing import still halts naming it."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

IMPORTER = "pkg/a.py"
PEER = "pkg/peer.py"
RUN_BYTES = b"from pkg.peer import present\n\nVALUE = present\n"
FOREIGN_BYTES = RUN_BYTES + b"from pkg.peer import missing\n"
OWN_MISSING_BYTES = b"from pkg.peer import missing\n\nVALUE = missing\n"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _world(tmp_path):
    """HEAD: `pkg.peer` defines `present` only. Tree: the peer is dirty (adds `extra`), the importer carries a foreign hunk importing `missing`."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / PEER).write_bytes(b"present = 1\n")
    (root / IMPORTER).write_bytes(b"VALUE = 0\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / PEER).write_bytes(b"present = 1\nextra = 2\n")
    (root / IMPORTER).write_bytes(FOREIGN_BYTES)
    return root


def test_a_foreign_hunk_in_the_tree_file_is_no_dependency_of_the_run_overlay(tmp_path):
    root = _world(tmp_path)

    cov._check_overlay_imports(root, [IMPORTER], run_id="run1", overrides={IMPORTER: RUN_BYTES})


def test_without_an_override_the_worktree_foreign_hunk_still_halts(tmp_path):
    root = _world(tmp_path)

    with pytest.raises(cov.CoTenantDependency, match="missing"):
        cov._check_overlay_imports(root, [IMPORTER], run_id="run1")


def test_the_run_own_override_importing_a_missing_symbol_halts_naming_it(tmp_path):
    root = _world(tmp_path)
    (root / IMPORTER).write_bytes(RUN_BYTES)

    with pytest.raises(cov.CoTenantDependency, match="missing") as caught:
        cov._check_overlay_imports(root, [IMPORTER], run_id="run1", overrides={IMPORTER: OWN_MISSING_BYTES})

    assert caught.value.missing == "symbol"


def test_the_overlay_can_change_a_worktree_clean_importer(tmp_path, monkeypatch):
    root = _world(tmp_path)
    monkeypatch.setattr(cov, "_prepare", lambda *a, **k: tmp_path)
    (root / IMPORTER).write_bytes(b"VALUE = 0\n")

    with pytest.raises(cov.CoTenantDependency, match="missing"):
        cov._prepare_guarded(
            root, tmp_path, "sha", None, [IMPORTER], None, {IMPORTER: OWN_MISSING_BYTES}, run_id="run1",
        )


def test_prepare_guarded_hands_the_overrides_to_the_import_check(tmp_path, monkeypatch):
    root = _world(tmp_path)
    monkeypatch.setattr(cov, "_prepare", lambda *a, **k: tmp_path)
    overrides = {IMPORTER: RUN_BYTES}

    assert cov._prepare_guarded(root, tmp_path, "sha", None, [IMPORTER], None, overrides, run_id="run1") == tmp_path

    with pytest.raises(cov.CoTenantDependency, match="missing"):
        cov._prepare_guarded(root, tmp_path, "sha", None, [IMPORTER], None, {IMPORTER: OWN_MISSING_BYTES}, run_id="run1")


def test_the_override_parse_adds_no_git_spawn(tmp_path, monkeypatch):
    root = _world(tmp_path)
    calls = []
    real = subprocess.run

    def counting(*a, **k):
        calls.append(a[0] if a else k.get("args"))
        return real(*a, **k)

    monkeypatch.setattr(subprocess, "run", counting)
    cov._check_overlay_imports(root, [IMPORTER], run_id="run1", overrides={IMPORTER: RUN_BYTES})
    with_override = len(calls)
    calls.clear()
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(root, [IMPORTER], run_id="run1")

    assert with_override <= len(calls)
