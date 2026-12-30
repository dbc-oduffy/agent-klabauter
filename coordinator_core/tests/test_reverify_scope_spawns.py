"""Tests for the reverify scope selector and the pre_existing split."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.reverify_scope import _SUITE_BOUND, TRIPWIRE_BOUND, select_tests
from coordinator_core.testing import git_setup


pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["pkg"]\n')
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/alpha.py", "X = 1\n")
    _write(tmp_path, "pkg/beta.py", "Y = 1\n")
    _write(tmp_path, "pkg/tests/__init__.py", "")
    _write(tmp_path, "pkg/tests/test_alpha.py", "def test_a():\n    pass\n")
    _write(tmp_path, "pkg/tests/test_uses_beta.py", "from pkg import beta\n\ndef test_b():\n    assert beta.Y\n")
    _write(tmp_path, "pkg/tests/test_other.py", "def test_o():\n    pass\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "change")


def test_only_test_file_changed_selects_that_file_alone(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/tests/test_other.py", "def test_o():\n    assert True\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tests"] == ["pkg/tests/test_other.py"]
    assert out["changed"] == ["pkg/tests/test_other.py"]
    assert out["fully_mapped"] is True


def test_changed_source_selects_mapped_test_not_unrelated(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/alpha.py", "X = 2\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tests"] == ["pkg/tests/test_alpha.py"]
    assert out["fully_mapped"] is True


def test_unmapped_source_selects_importing_test_via_closure(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/beta.py", "Y = 2\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tests"] == ["pkg/tests/test_uses_beta.py"]
    assert out["fully_mapped"] is True


def test_a_non_test_importers_own_tests_are_not_selected(repo: Path) -> None:
    _write(repo, "pkg/gamma.py", "def load(root, path):\n    return path\n")
    _write(repo, "pkg/delta.py", "from pkg import gamma\n\ndef prune(p):\n    return gamma.load(p)\n")
    _write(repo, "pkg/tests/test_delta.py", "def test_d():\n    pass\n")
    _write(repo, "pkg/tests/test_gamma.py", "def test_g():\n    pass\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/gamma.py", "def load(root, path):\n    return root, path\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tests"] == ["pkg/tests/test_gamma.py"]
    assert out["fully_mapped"] is True
    assert out["notice"] == ""


def _wide_graph(repo: Path, importers: int, owners: int) -> str:
    """A hub module imported by ``importers`` modules each with a mapped test, plus ``owners`` tests importing it."""
    _write(repo, "pkg/hub.py", "V = 1\n")
    _write(repo, "pkg/tests/test_hub.py", "def test_h():\n    pass\n")
    for i in range(importers):
        _write(repo, f"pkg/user_{i:03d}.py", "from pkg import hub\n")
        _write(repo, f"pkg/tests/test_user_{i:03d}.py", "def test_u():\n    pass\n")
    for i in range(owners):
        _write(repo, f"pkg/tests/test_owner_{i:03d}.py", "from pkg import hub\n\ndef test_o():\n    assert hub.V\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/hub.py", "V = 2\n")
    _commit(repo)
    return base


def test_a_wide_import_graph_selects_only_the_hubs_direct_test_owners(repo: Path) -> None:
    base = _wide_graph(repo, importers=80, owners=3)
    out = select_tests(repo, base)
    assert out["tests"] == [
        "pkg/tests/test_hub.py",
        "pkg/tests/test_owner_000.py",
        "pkg/tests/test_owner_001.py",
        "pkg/tests/test_owner_002.py",
    ]
    assert out["notice"] == ""


def test_a_suite_sized_owner_set_narrows_with_a_notice(repo: Path) -> None:
    base = _wide_graph(repo, importers=5, owners=_SUITE_BOUND + 20)
    out = select_tests(repo, base)
    assert len(out["tests"]) == _SUITE_BOUND
    assert "pkg/tests/test_hub.py" in out["tests"]
    assert "narrowed" in out["notice"] and f"{_SUITE_BOUND}-owner-file bound" in out["notice"]
    assert "dropped 21 owner tests" in out["notice"]
    assert out["fully_mapped"] is True


def test_the_owner_bound_caps_a_reverify_at_ten_owner_files_beside_the_touched(repo: Path) -> None:
    assert _SUITE_BOUND == 10
    _wide_graph(repo, importers=0, owners=40)
    _write(repo, "pkg/tests/test_own_a.py", "def test_a():\n    pass\n")
    _commit(repo)
    mid = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/tests/test_own_a.py", "def test_a():\n    assert True\n")
    _write(repo, "pkg/hub.py", "V = 3\n")
    _commit(repo)
    out = select_tests(repo, mid)
    assert len(out["tests"]) == 1 + 10
    assert "pkg/tests/test_own_a.py" in out["tests"]
    assert "dropped 31 owner tests" in out["notice"]


def test_touched_tests_are_never_dropped_by_the_bound(repo: Path) -> None:
    n = _SUITE_BOUND + 5
    for i in range(n):
        _write(repo, f"pkg/tests/test_t_{i:03d}.py", "def test_t():\n    pass\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    for i in range(n):
        _write(repo, f"pkg/tests/test_t_{i:03d}.py", "def test_t():\n    assert True\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert len(out["tests"]) == n
    assert out["notice"] == ""


def test_unrelated_module_mentioning_leaf_name_is_not_an_importer(repo: Path) -> None:
    _write(repo, "pkg/gamma.py", "Z = 1\n")
    _write(repo, "pkg/delta.py", "# gamma is only mentioned here\n")
    _write(repo, "pkg/tests/test_delta.py", "def test_d():\n    pass\n")
    _write(repo, "pkg/tests/test_gamma.py", "def test_g():\n    pass\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/gamma.py", "Z = 2\n")
    _commit(repo)
    assert select_tests(repo, base)["tests"] == ["pkg/tests/test_gamma.py"]


_ORACLE_HEAD = "6011210b7d"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_live_run_writes_commit_selection_is_bounded_in_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from coordinator_core.ops import reverify_scope

    probe = subprocess.run(
        ["git", "cat-file", "-e", f"{_ORACLE_HEAD}^{{commit}}"], cwd=_REPO_ROOT, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if probe.returncode != 0:
        pytest.skip(f"{_ORACLE_HEAD} not in this checkout")
    spawns: list = []
    real = reverify_scope.run_git

    def counting(argv, *a, **kw):
        spawns.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(reverify_scope, "run_git", counting)
    start = time.process_time()
    out = select_tests(_REPO_ROOT, f"{_ORACLE_HEAD}~1", _ORACLE_HEAD)
    elapsed_ms = (time.process_time() - start) * 1000
    touched = [p for p in out["changed"] if p.endswith(".py") and p.rsplit("/", 1)[-1].startswith("test_")]
    assert set(touched) <= set(out["tests"])
    assert len(out["tests"]) <= len(touched) + _SUITE_BOUND
    assert len([s for s in spawns if s[0] == "grep"]) == 1
    assert [s[0] for s in spawns] == ["diff", "ls-files", "grep"]
    assert elapsed_ms < 500, f"select_tests took {elapsed_ms:.0f}ms process time"


def test_tripwires_hold_the_importing_test_and_never_a_touched_or_mapped_one(repo: Path) -> None:
    _write(repo, "pkg/sub/tests/test_wide_beta.py", "from pkg import beta\n\ndef test_w():\n    assert beta.Y\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/beta.py", "Y = 2\n")
    _write(repo, "pkg/alpha.py", "X = 2\n")
    _write(repo, "pkg/tests/test_other.py", "def test_o():\n    assert True\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tripwires"] == []
    assert "pkg/tests/test_uses_beta.py" in out["tests"]
    assert "pkg/sub/tests/test_wide_beta.py" in out["tests"]
    assert not set(out["tripwires"]) & set(out["tests"])
    assert out["tripwires_not_selected"] == []


def test_tripwires_are_capped_by_the_tripwire_bound_and_exclude_every_owned_file(repo: Path) -> None:
    base = _wide_graph(repo, importers=5, owners=_SUITE_BOUND + 20)
    out = select_tests(repo, base)
    assert len(out["tests"]) == _SUITE_BOUND
    assert len(out["tripwires"]) == TRIPWIRE_BOUND
    assert len(out["tripwires_not_selected"]) == 21 - TRIPWIRE_BOUND
    assert not set(out["tripwires"]) & set(out["tests"])
    assert not set(out["tripwires_not_selected"]) & set(out["tests"])
    assert not set(out["tripwires"]) & set(out["tripwires_not_selected"])
    assert "reverify tripwires capped" in out["notice"] and "narrowed" in out["notice"]


def test_the_selection_never_exceeds_touched_plus_owner_plus_tripwire_bounds(repo: Path) -> None:
    base = _wide_graph(repo, importers=0, owners=60)
    out = select_tests(repo, base)
    assert len(out["tests"]) + len(out["tripwires"]) == _SUITE_BOUND + TRIPWIRE_BOUND
    assert len(out["tripwires_not_selected"]) == 61 - _SUITE_BOUND - TRIPWIRE_BOUND


def test_same_package_tripwires_rank_before_other_packages(repo: Path) -> None:
    for i in range(TRIPWIRE_BOUND):
        _write(repo, f"pkg/sub/tests/test_a_{i:03d}.py", "from pkg import beta\n\ndef test_x():\n    assert beta.Y\n")
    for i in range(_SUITE_BOUND + 2):
        _write(repo, f"pkg/tests/test_b_{i:03d}.py", "from pkg import beta\n\ndef test_y():\n    assert beta.Y\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/beta.py", "Y = 3\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert all(t.startswith("pkg/tests/") for t in out["tests"])
    assert all(t.startswith("pkg/tests/") for t in out["tripwires"][:3])
    assert len(out["tripwires"]) == TRIPWIRE_BOUND
    assert any(t.startswith("pkg/sub/") for t in out["tripwires_not_selected"])


def test_source_with_no_covering_test_is_not_fully_mapped(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/gamma.py", "Z = 1\n")
    _commit(repo)
    out = select_tests(repo, base)
    assert out["tests"] == []
    assert out["fully_mapped"] is False


def _js_repo(tmp_path: Path) -> Path:
    """A TypeScript consumer: no pyproject, no pytest testpaths."""
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "src/x.ts", "export const x = 1;\n")
    _write(tmp_path, "src/y.ts", "export const y = 1;\n")
    _write(tmp_path, "src/z.ts", "export const z = 1;\n")
    _write(tmp_path, "test/x.test.ts", "test('x', () => {});\n")
    _write(tmp_path, "test/y.spec.tsx", "test('y', () => {});\n")
    _write(tmp_path, "test/other.test.js", "test('o', () => {});\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_js_source_and_test_diff_selects_the_test_with_no_pyproject(tmp_path: Path) -> None:
    root = _js_repo(tmp_path)
    base = _git(root, "rev-parse", "HEAD")
    _write(root, "src/x.ts", "export const x = 2;\n")
    _write(root, "test/x.test.ts", "test('x', () => { /* edited */ });\n")
    _commit(root)
    out = select_tests(root, base)
    assert out["tests"] == ["test/x.test.ts"]
    assert out["fully_mapped"] is True


def test_js_source_selects_stem_matched_test_not_unrelated(tmp_path: Path) -> None:
    root = _js_repo(tmp_path)
    base = _git(root, "rev-parse", "HEAD")
    _write(root, "src/y.ts", "export const y = 2;\n")
    _commit(root)
    out = select_tests(root, base)
    assert out["tests"] == ["test/y.spec.tsx"]


def test_edited_js_test_selects_itself(tmp_path: Path) -> None:
    root = _js_repo(tmp_path)
    base = _git(root, "rev-parse", "HEAD")
    _write(root, "test/other.test.js", "test('o', () => { /* edited */ });\n")
    _commit(root)
    assert select_tests(root, base)["tests"] == ["test/other.test.js"]


def test_js_source_with_no_test_selects_nothing_and_is_not_fully_mapped(tmp_path: Path) -> None:
    root = _js_repo(tmp_path)
    base = _git(root, "rev-parse", "HEAD")
    _write(root, "src/z.ts", "export const z = 2;\n")
    _commit(root)
    out = select_tests(root, base)
    assert out["tests"] == []
    assert out["fully_mapped"] is False


def test_js_stem_does_not_select_a_python_test_and_the_index_is_one_spawn(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import reverify_scope

    _write(repo, "pkg/alpha.ts", "export const a = 1;\n")
    _write(repo, "web/alpha.test.ts", "test('a', () => {});\n")
    _commit(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "pkg/alpha.ts", "export const a = 2;\n")
    _commit(repo)
    spawns: list = []
    real = reverify_scope.run_git
    monkeypatch.setattr(reverify_scope, "run_git", lambda args, **kw: (spawns.append(args[0]), real(args, **kw))[1])
    out = select_tests(repo, base)
    assert out["tests"] == ["web/alpha.test.ts"]
    assert spawns.count("ls-files") == 1


def test_deleted_file_is_dropped(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "pkg/tests/test_other.py").unlink()
    _commit(repo)
    out = select_tests(repo, base)
    assert out["changed"] == []
    assert out["tests"] == []


def _bare_repo(root: Path, with_pyproject: bool) -> str:
    """A repo whose ``tools/ops`` directory tracks nothing before the changed source; returns the base sha."""
    _git(root, "init", "-q")
    _write(root, "README.md", "x\n")
    if with_pyproject:
        _write(root, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tools"]\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    _write(root, "tools/ops/ops.py", "def f():\n    return 1\n")
    _commit(root)
    return base


def test_untracked_stem_mapped_test_beside_a_committed_source_is_selected(tmp_path: Path) -> None:
    base = _bare_repo(tmp_path, with_pyproject=True)
    _write(tmp_path, "tools/ops/test_ops.py", "def test_f():\n    pass\n")
    out = select_tests(tmp_path, base)
    assert out["tests"] == ["tools/ops/test_ops.py"]
    assert out["fully_mapped"] is True


def test_untracked_adjacent_test_is_selected_with_no_pyproject_testpaths(tmp_path: Path) -> None:
    base = _bare_repo(tmp_path, with_pyproject=False)
    _write(tmp_path, "tools/ops/test_ops.py", "def test_f():\n    pass\n")
    assert select_tests(tmp_path, base)["tests"] == ["tools/ops/test_ops.py"]


def test_untracked_non_stem_mapped_importing_test_is_selected(tmp_path: Path) -> None:
    base = _bare_repo(tmp_path, with_pyproject=False)
    _write(tmp_path, "tools/ops/test_x.py", "from tools.ops import ops\n\ndef test_f():\n    assert ops.f()\n")
    _write(tmp_path, "tools/ops/test_unrelated.py", "def test_u():\n    pass\n")
    assert select_tests(tmp_path, base)["tests"] == ["tools/ops/test_x.py"]


def test_untracked_test_in_tests_subdir_is_selected(tmp_path: Path) -> None:
    base = _bare_repo(tmp_path, with_pyproject=False)
    _write(tmp_path, "tools/ops/tests/test_ops.py", "def test_f():\n    pass\n")
    assert select_tests(tmp_path, base)["tests"] == ["tools/ops/tests/test_ops.py"]


def test_no_candidate_test_on_disk_still_selects_nothing(tmp_path: Path) -> None:
    base = _bare_repo(tmp_path, with_pyproject=False)
    _write(tmp_path, "tools/ops/helper.py", "X = 1\n")
    out = select_tests(tmp_path, base)
    assert out["tests"] == []
    assert out["fully_mapped"] is False


def test_untracked_test_outside_declared_testpaths_is_not_selected(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["other"]\n')
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    _write(tmp_path, "tools/ops/ops.py", "def f():\n    return 1\n")
    _commit(tmp_path)
    _write(tmp_path, "tools/ops/test_ops.py", "def test_f():\n    pass\n")
    assert select_tests(tmp_path, base)["tests"] == []


def test_select_for_paths_owns_an_untracked_adjacent_test_when_both_are_untracked(tmp_path: Path) -> None:
    from coordinator_core.ops.reverify_scope import select_for_paths

    _git(tmp_path, "init", "-q")
    _write(tmp_path, "tools/ops/ops.py", "def f():\n    return 1\n")
    _write(tmp_path, "tools/ops/test_ops.py", "def test_f():\n    pass\n")
    out = select_for_paths(tmp_path, ["tools/ops/ops.py"], [])
    assert out["owned"] == ["tools/ops/test_ops.py"]


def test_select_for_paths_selects_an_untracked_importing_test(tmp_path: Path) -> None:
    from coordinator_core.ops.reverify_scope import select_for_paths

    _write(tmp_path, "tools/ops/ops.py", "def f():\n    return 1\n")
    _write(tmp_path, "tools/ops/test_x.py", "from tools.ops import ops\n")
    out = select_for_paths(tmp_path, ["tools/ops/ops.py"], [])
    assert out["owned"] == ["tools/ops/test_x.py"]


def test_untracked_adjacent_scan_adds_no_git_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import reverify_scope

    base = _bare_repo(tmp_path, with_pyproject=False)
    _write(tmp_path, "tools/ops/test_ops.py", "def test_f():\n    pass\n")
    spawns: list = []
    real = reverify_scope.run_git
    monkeypatch.setattr(reverify_scope, "run_git", lambda args, **kw: (spawns.append(args[0]), real(args, **kw))[1])
    select_tests(tmp_path, base)
    assert spawns == ["diff", "ls-files", "grep"]


def test_unknown_base_raises(repo: Path) -> None:
    with pytest.raises(ValueError):
        select_tests(repo, None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        select_tests(repo, "deadbeef" * 5)
