"""Unit tests for the import_closure detector against real throwaway git repos."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import HeadView, import_closure, leak_gate
from coordinator_core.authoring_leaks.tests._git_fixture import git as _git, write as _write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/b.py", "def old_fn():\n    pass\n")
    _write(tmp_path, "pkg/a.py", "x = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _gate(root, paths):
    return leak_gate(root, paths, detectors=[import_closure])


def test_falsifier_import_of_uncommitted_name_refuses(repo) -> None:
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/a.py", "from pkg.b import new_fn\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "imports new_fn from pkg.b; pkg/b.py is uncommitted in the worktree" in out.diagnostics[0]
    assert "pkg/a.py:1" in out.diagnostics[0]


def test_definer_in_commit_passes(repo) -> None:
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/a.py", "from pkg.b import new_fn\n")
    assert _gate(repo, ["pkg/a.py", "pkg/b.py"]).passed


def test_existing_name_at_head_passes(repo) -> None:
    _write(repo, "pkg/a.py", "from pkg.b import old_fn\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_new_untracked_module_refuses(repo) -> None:
    _write(repo, "pkg/c.py", "y = 1\n")
    _write(repo, "pkg/a.py", "import pkg.c\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "pkg/c.py is uncommitted in the worktree" in out.diagnostics[0]


def test_new_untracked_module_in_commit_passes(repo) -> None:
    _write(repo, "pkg/c.py", "y = 1\n")
    _write(repo, "pkg/a.py", "import pkg.c\n")
    assert _gate(repo, ["pkg/a.py", "pkg/c.py"]).passed


def test_submodule_from_import(repo) -> None:
    _write(repo, "pkg/c.py", "y = 1\n")
    _write(repo, "pkg/a.py", "from pkg import c\n")
    assert not _gate(repo, ["pkg/a.py"]).passed
    assert _gate(repo, ["pkg/a.py", "pkg/c.py"]).passed
    _write(repo, "pkg/a.py", "from pkg import b\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_deleted_target_refuses(repo) -> None:
    (repo / "pkg/b.py").unlink()
    _write(repo, "pkg/a.py", "import pkg.b\n")
    out = _gate(repo, ["pkg/a.py", "pkg/b.py"])
    assert not out.passed
    assert "deleted by this commit" in out.diagnostics[0]


def test_relative_import(repo) -> None:
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/a.py", "from .b import new_fn\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed and "imports new_fn from pkg.b" in out.diagnostics[0]


def test_binding_forms_satisfy(repo) -> None:
    _write(
        repo, "pkg/b.py",
        "import os\nfrom typing import Any as T\nA = 1\nB: int = 2\nclass K: ...\n"
        "if A:\n    C = 3\ntry:\n    D = 4\nexcept Exception:\n    D = 5\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "b")
    _write(repo, "pkg/a.py", "from pkg.b import os, T, A, B, K, C, D\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_star_import_and_getattr_satisfy(repo) -> None:
    _write(repo, "pkg/b.py", "from os.path import *\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "star")
    _write(repo, "pkg/a.py", "from pkg.b import anything\n")
    assert _gate(repo, ["pkg/a.py"]).passed
    _write(repo, "pkg/b.py", "def __getattr__(n):\n    return n\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ga")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_name_missing_everywhere_is_absent_from_head(repo) -> None:
    # b.py is edited in the worktree only, so the target is parsed and the name is nowhere.
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\n# edited\n")
    _write(repo, "pkg/a.py", "from pkg.b import nowhere\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "pkg/b.py is absent from HEAD" in out.diagnostics[0]


def test_third_party_and_stdlib_ignored(repo) -> None:
    _write(repo, "pkg/a.py", "import os\nimport yaml\nfrom collections import nope\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_type_checking_branch_skipped(repo) -> None:
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/a.py", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pkg.b import new_fn\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_syntax_error_skipped(repo) -> None:
    _write(repo, "pkg/a.py", "from pkg.b import (\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_no_added_import_line_or_dirty_alias_read_skips_parse(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, "pkg/a.py", "x = 2\n")

    def _boom(*a, **k):
        raise AssertionError("parsed")

    monkeypatch.setattr(import_closure.ast, "parse", _boom)
    assert _gate(repo, ["pkg/a.py"]).passed


def _falsifier_repo(repo, caller_body: str = "    return li.old_fn() + li.new_fn()\n", head_body: str = "    return li.old_fn()\n", imp: str = "from pkg import li") -> None:
    _write(repo, "pkg/caller.py", f"def run():\n    {imp}\n{head_body}")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "caller")
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/caller.py", f"def run():\n    {imp}\n{caller_body}")


def test_attribute_read_of_uncommitted_name_refuses(repo) -> None:
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "li")
    _falsifier_repo(repo)
    out = _gate(repo, ["pkg/caller.py"])
    assert not out.passed
    assert sum("import_closure --" in d for d in out.diagnostics) == 1
    assert "references new_fn from pkg.li; pkg/li.py is uncommitted in the worktree" in out.diagnostics[0]
    assert "pkg/caller.py:3" in out.diagnostics[0]


def test_attribute_read_with_definer_in_gate_passes(repo) -> None:
    _falsifier_repo(repo)
    assert _gate(repo, ["pkg/caller.py", "pkg/li.py"]).passed


@pytest.mark.parametrize(
    "imp,body",
    [
        ("import pkg.li as x", "    return x.new_fn()\n"),
        ("import pkg.li", "    return pkg.li.new_fn()\n"),
        ("from . import li", "    return li.new_fn()\n"),
    ],
)
def test_attribute_read_import_forms_refuse(repo, imp, body) -> None:
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "li")
    _falsifier_repo(repo, caller_body=body, head_body="    return None\n", imp=imp)
    out = _gate(repo, ["pkg/caller.py"])
    assert not out.passed
    assert "references new_fn from pkg.li" in out.diagnostics[0]


def test_attribute_read_of_unchanged_target_does_not_parse(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n")
    _write(repo, "pkg/caller.py", "def run():\n    from pkg import li\n    return li.old_fn()\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "li")
    _write(repo, "pkg/caller.py", "def run():\n    from pkg import li\n    return li.old_fn() + 1\n")

    def _boom(*a, **k):
        raise AssertionError("parsed")

    monkeypatch.setattr(import_closure.ast, "parse", _boom)
    assert _gate(repo, ["pkg/caller.py"]).passed


def test_attribute_name_absent_everywhere_is_not_reported(repo) -> None:
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "li")
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n# edited\n")
    _write(repo, "pkg/caller.py", "def run():\n    from pkg import li\n    return li.ghost()\n")
    assert _gate(repo, ["pkg/caller.py"]).passed


def test_shadowed_alias_is_not_reported(repo) -> None:
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "li")
    _write(repo, "pkg/li.py", "def old_fn():\n    pass\n\ndef new_fn():\n    pass\n")
    _write(repo, "pkg/caller.py", "def run():\n    from pkg import li\n    li = object()\n    return li.new_fn()\n")
    assert _gate(repo, ["pkg/caller.py"]).passed


def test_package_attribute_that_is_a_committed_submodule_passes(repo) -> None:
    _write(repo, "pkg/__init__.py", "# edited\n")
    _write(repo, "pkg/caller.py", "import pkg\n\ndef run():\n    return pkg.b.old_fn()\n")
    assert _gate(repo, ["pkg/caller.py"]).passed


def test_non_py_and_missing_worktree_paths_ignored(repo) -> None:
    _write(repo, "notes.md", "from pkg.b import new_fn\n")
    assert _gate(repo, ["notes.md", "pkg/gone.py"]).passed


def test_parenthesised_import_continuation_triggers(repo) -> None:
    _write(repo, "pkg/a.py", "from pkg.b import (\n    old_fn,\n)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "paren")
    _write(repo, "pkg/b.py", "def old_fn():\n    pass\n\n# edited\n")
    _write(repo, "pkg/a.py", "from pkg.b import (\n    old_fn,\n    ghost,\n)\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed and "imports ghost from pkg.b" in out.diagnostics[0]


_LAZY = "def f():\n    from coordinator_core.guard_messages.alternative_record import X\n    return X\n"


@pytest.fixture
def cc_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "coordinator_core/__init__.py", "")
    _write(tmp_path, "coordinator_core/guard.py", "def f():\n    return 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _write(tmp_path, "coordinator_core/guard_messages/__init__.py", "")
    _write(tmp_path, "coordinator_core/guard_messages/alternative_record.py", "X = 1\n")
    _write(tmp_path, "coordinator_core/guard.py", _LAZY)
    return tmp_path


def _detect(root, paths, **kw):
    return import_closure.detect(root, paths, HeadView(root, import_closure.candidates(paths)), **kw)


def test_function_local_import_of_untracked_package_is_found(cc_repo) -> None:
    out = _detect(cc_repo, ["coordinator_core/guard.py"])
    assert len(out) == 1 and "guard_messages" in out[0].detail


def test_landed_text_without_the_import_yields_none(cc_repo) -> None:
    assert _detect(cc_repo, ["coordinator_core/guard.py"], landed_text=lambda rel: "def f():\n    return 1\n") == []


def test_landed_text_with_the_import_is_judged_over_the_worktree(cc_repo) -> None:
    _write(cc_repo, "coordinator_core/guard.py", "def f():\n    return 1\n")
    assert _detect(cc_repo, ["coordinator_core/guard.py"]) == []
    assert len(_detect(cc_repo, ["coordinator_core/guard.py"], landed_text=lambda rel: _LAZY)) == 1


def test_publish_gate_reports_the_same_module_over_the_committed_tree(cc_repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    import importlib.util

    gate_path = Path(__file__).resolve().parents[3] / "coordinator" / "lib" / "percolate" / "import_closure.py"
    spec = importlib.util.spec_from_file_location("_percolate_import_closure", gate_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tree = tmp_path_factory.mktemp("committed")
    _write(tree, "coordinator_core/__init__.py", "")
    _write(tree, "coordinator_core/guard.py", _LAZY)
    _, violations = mod.find_import_closure_violations(tree)
    assert any("guard_messages" in entry for _, entry in violations)
    assert any("guard_messages" in f.detail for f in _detect(cc_repo, ["coordinator_core/guard.py"]))


def test_owned_finding_is_suffixed_with_run_id_in_one_batched_call(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake(root, paths, **kw) -> dict[str, str]:
        calls.append(list(paths))
        return {"pkg/c.py": "run-xyz"}

    monkeypatch.setattr(import_closure.run_owner, "owning_runs", fake)
    _write(repo, "pkg/c.py", "y = 1\n")
    _write(repo, "pkg/d.py", "z = 1\n")
    _write(repo, "pkg/a.py", "import pkg.c\nimport pkg.d\n")
    out = _gate(repo, ["pkg/a.py"])
    assert calls == [["pkg/c.py", "pkg/d.py"]]
    joined = "\n".join(out.diagnostics)
    assert "pkg/c.py is uncommitted in the worktree; owned by live run run-xyz" in joined
    assert "pkg/d.py is uncommitted in the worktree" in joined
    assert "pkg/d.py is uncommitted in the worktree; owned" not in joined


def test_unowned_finding_is_unchanged(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(import_closure.run_owner, "owning_runs", lambda *a, **k: {})
    _write(repo, "pkg/c.py", "y = 1\n")
    _write(repo, "pkg/a.py", "import pkg.c\n")
    out = _gate(repo, ["pkg/a.py"])
    assert "pkg/c.py is uncommitted in the worktree" in out.diagnostics[0]
    assert "owned by" not in out.diagnostics[0]


def test_no_finding_never_calls_owning_runs(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("owning_runs called")

    monkeypatch.setattr(import_closure.run_owner, "owning_runs", boom)
    _write(repo, "pkg/a.py", "from pkg.b import old_fn\n")
    assert _gate(repo, ["pkg/a.py"]).passed


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "README.md", "x\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_flat_scripts_sibling_untracked_is_found(bare) -> None:
    _write(bare, "scripts/helper.py", "y = 1\n")
    _write(bare, "scripts/a.py", "import helper\n")
    out = _gate(bare, ["scripts/a.py"])
    assert not out.passed
    assert "scripts/a.py:1" in out.diagnostics[0]
    assert "scripts/helper.py is uncommitted in the worktree" in out.diagnostics[0]


def test_flat_scripts_sibling_in_commit_passes(bare) -> None:
    _write(bare, "scripts/helper.py", "y = 1\n")
    _write(bare, "scripts/a.py", "from helper import y\n")
    assert _gate(bare, ["scripts/a.py", "scripts/helper.py"]).passed


def test_src_layout_untracked_module_is_found(bare) -> None:
    _write(bare, "src/mypkg/__init__.py", "")
    _git(bare, "add", "-A")
    _git(bare, "commit", "-q", "-m", "pkg")
    _write(bare, "src/mypkg/new.py", "y = 1\n")
    _write(bare, "tests/test_a.py", "from mypkg.new import y\n")
    out = _gate(bare, ["tests/test_a.py"])
    assert not out.passed
    assert "src/mypkg/new.py is uncommitted in the worktree" in out.diagnostics[0]


def test_a33de71574_shape_namespace_package_untracked_module(bare) -> None:
    _write(bare, "project_rag_core/x.py", "z = 1\n")
    _git(bare, "add", "-A")
    _git(bare, "commit", "-q", "-m", "x")
    _write(bare, "project_rag_core/response_tokens.py", "def count():\n    pass\n")
    _write(bare, "project_rag_core/x.py", "z = 1\nfrom project_rag_core.response_tokens import count\n")
    out = _gate(bare, ["project_rag_core/x.py"])
    assert not out.passed
    assert "project_rag_core/response_tokens.py is uncommitted in the worktree" in out.diagnostics[0]
    assert "project_rag_core/x.py:2" in out.diagnostics[0]


def test_stdlib_and_third_party_yield_no_finding_in_flat_layout(bare) -> None:
    _write(bare, "scripts/helper.py", "y = 1\n")
    _write(bare, "scripts/a.py", "import json\nimport yaml\nfrom os import path\n")
    assert _gate(bare, ["scripts/a.py"]).passed


def test_public_discovery_helpers(tmp_path: Path) -> None:
    assert import_closure.module_files("a.b", ("", "src/")) == ["a/b.py", "a/b/__init__.py", "src/a/b.py", "src/a/b/__init__.py"]
    assert import_closure.prefixes("pkg/x.py") == ("", "pkg/", "src/")
    assert import_closure.read_text(tmp_path / "absent.py") is None
