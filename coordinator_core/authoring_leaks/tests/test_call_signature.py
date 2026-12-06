"""Unit tests for the call_signature detector against real throwaway git repos."""

from __future__ import annotations

import ast

import pytest

from coordinator_core.authoring_leaks import HeadView, call_signature, import_closure, leak_gate
from coordinator_core.authoring_leaks.tests._git_fixture import git as _git, write as _write
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_HEAD_B = "def f(a):\n    return a\n"
_DIRTY_B = "def f(a, withheld=None):\n    return a\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/b.py", _HEAD_B)
    _write(tmp_path, "pkg/a.py", "x = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _gate(root, paths, **kw):
    return leak_gate(root, paths, detectors=[call_signature], **kw)


def _dirty(repo) -> None:
    _write(repo, "pkg/b.py", _DIRTY_B)


def test_keyword_leak_refuses_and_names_callee(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, withheld=2)\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "call_signature" in out.diagnostics[0]
    assert "unexpected keyword argument 'withheld'" in out.diagnostics[0]
    assert "add pkg/b.py to this commit" in out.diagnostics[0]
    assert "pkg/a.py:3" in out.diagnostics[0]


def test_arity_leak_refuses(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, 2)\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "too many positional arguments" in out.diagnostics[0]


def test_callee_in_gate_paths_gives_no_finding(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, withheld=2)\n")
    texts = {"pkg/a.py": "import pkg.b as b\n\nb.f(1, withheld=2)\n", "pkg/b.py": _DIRTY_B}
    assert _gate(repo, ["pkg/a.py", "pkg/b.py"], landed_text=texts.get).passed
    assert _gate(repo, ["pkg/a.py", "pkg/b.py"]).passed


def test_landed_text_replaces_the_worktree_read(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "x = 1\n")
    texts = {"pkg/a.py": "import pkg.b as b\n\nb.f(1, withheld=2)\n"}
    assert not _gate(repo, ["pkg/a.py"], landed_text=texts.get).passed


def test_call_failing_against_both_texts_gives_no_finding(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, nope=2)\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_clean_callee_never_parses_the_landing_file(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, withheld=2)\n")
    parses = []
    real = ast.parse
    monkeypatch.setattr(ast, "parse", lambda *a, **k: parses.append(a) or real(*a, **k))
    assert _gate(repo, ["pkg/a.py"]).passed
    assert parses == []


def test_relative_import_is_resolved(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "from . import b\n\nb.f(1, withheld=2)\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "add pkg/b.py" in out.diagnostics[0]


def test_parenthesised_bare_name_import_is_refused(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "from pkg.b import (\n    f,\n)\n\n\ndef g():\n    return f(1, withheld=2)\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "pkg.b.f" in out.diagnostics[0]
    assert "pkg/a.py:7" in out.diagnostics[0]


def test_call_accepted_at_head_gives_no_finding(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1)\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_splat_typeerror_decorated_and_new_function_abstain(repo) -> None:
    _write(repo, "pkg/b.py", "import functools\n\n\ndef f(a):\n    return a\n\n\n@functools.cache\ndef d(a):\n    return a\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    _write(
        repo,
        "pkg/b.py",
        "import functools\n\n\ndef f(a, withheld=None):\n    return a\n\n\n@functools.cache\ndef d(a, w=None):\n    return a\n\n\ndef n(a):\n    return a\n",
    )
    _write(
        repo,
        "pkg/a.py",
        "import pytest\nimport pkg.b as b\n\nb.f(1, **{})\nb.f(*[1], withheld=2)\nb.d(1, w=2)\nb.n(1, 2)\n"
        "with pytest.raises(TypeError):\n    b.f(1, withheld=2)\n",
    )
    assert _gate(repo, ["pkg/a.py"]).passed


def test_aliased_from_import_and_multiline_call_leak(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "from pkg.b import f as g\n\n\ndef run():\n    return g(\n        1,\n        withheld=(2),\n    )\n")
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "pkg/a.py:5" in out.diagnostics[0]


def test_calls_that_bind_at_head_pass_with_a_changed_signature(repo) -> None:
    _dirty(repo)
    _write(repo, "pkg/a.py", "from pkg.b import f\n\n\ndef run():\n    return f(1) + f(a=2)\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_default_leak_gate_path_sees_the_dirty_callee(repo) -> None:
    """The shared HeadView holds no callee path, so detect must build its own."""
    _dirty(repo)
    _write(repo, "pkg/a.py", "import pkg.b as b\n\nb.f(1, withheld=2)\n")
    out = leak_gate(repo, ["pkg/a.py"], detectors=[import_closure, call_signature])
    assert not out.passed
    assert any("call_signature" in d for d in out.diagnostics)


def test_keyword_line_added_to_an_existing_multiline_call_leaks(repo) -> None:
    head_a = "from pkg.b import f\n\n\ndef run():\n    return f(\n        1,\n    )\n"
    _write(repo, "pkg/a.py", head_a)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "landing")
    _dirty(repo)
    _write(repo, "pkg/a.py", head_a.replace("        1,\n", "        1,\n        withheld=2,\n"))
    out = _gate(repo, ["pkg/a.py"])
    assert not out.passed
    assert "add pkg/b.py to this commit" in out.diagnostics[0]


def test_landing_lines_the_commit_does_not_touch_are_not_judged(repo) -> None:
    head_a = "from pkg.b import f\n\n\ndef run():\n    return f(1, withheld=2)\n"
    _write(repo, "pkg/a.py", head_a)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "landing already calls it")
    _dirty(repo)
    assert _gate(repo, ["pkg/a.py"]).passed
    _write(repo, "pkg/a.py", head_a + "\n\nY = 1\n")
    assert _gate(repo, ["pkg/a.py"]).passed


def test_crlf_checkout_of_an_unedited_callee_is_not_dirty_but_an_edit_is(repo) -> None:
    view = HeadView(repo, ["pkg/b.py"])
    _write(repo, "pkg/b.py", _HEAD_B.replace("\n", "\r\n"))
    assert call_signature._dirty_text(view, "pkg/b.py") is None
    _write(repo, "pkg/b.py", _DIRTY_B.replace("\n", "\r\n"))
    assert call_signature._dirty_text(view, "pkg/b.py") == _DIRTY_B


_SPAWN_HEAD = (
    "from typing import Sequence\n\n\n"
    "def spawn_detached(\n"
    "    repo_root: str,\n"
    "    script_path: str,\n"
    "    args: Sequence[str] | None = None,\n"
    '    env_extra: "dict | None" = None,\n'
    "    site_free: bool = False,\n"
    '    stderr_path: "str | os.PathLike | None" = None,\n'
    ") -> bool:\n"
    '    """Spawn."""\n'
    "    return True\n"
)
_SPAWN_DIRTY = _SPAWN_HEAD.replace(
    "= None,\n) -> bool:", "= None,\n    *,\n    low_priority: bool = False,\n) -> bool:"
)
_RECOMPOSE_HEAD = (
    "from pathlib import Path\n\n\n"
    "def _spawn_recompose(root, run_id):\n"
    "    from pkg.detached import spawn_detached\n\n"
    '    script = Path("halt_resume_build.py")\n'
    "    try:\n"
    "        return bool(spawn_detached(str(root), str(script), [str(root), run_id]))\n"
    "    except Exception:\n"
    "        return False\n"
)
_RECOMPOSE_NEW = _RECOMPOSE_HEAD.replace("[str(root), run_id]))", "[str(root), run_id], low_priority=True))")


@pytest.fixture
def spawn_repo(repo: Path) -> Path:
    _write(repo, "pkg/detached.py", _SPAWN_HEAD)
    _write(repo, "pkg/caller.py", _RECOMPOSE_HEAD)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "spawn_detached and its caller")
    _git(repo, "gc", "-q")
    _write(repo, "pkg/detached.py", _SPAWN_DIRTY)
    _write(repo, "pkg/caller.py", _RECOMPOSE_NEW)
    return repo


def test_a_function_local_import_call_of_a_keyword_only_param_only_the_dirty_callee_has_refuses(spawn_repo) -> None:
    out = _gate(spawn_repo, ["pkg/caller.py"])
    assert not out.passed
    assert "call_signature" in out.diagnostics[0]
    assert "pkg/caller.py:9" in out.diagnostics[0]
    assert "unexpected keyword argument 'low_priority'" in out.diagnostics[0]
    assert "add pkg/detached.py to this commit" in out.diagnostics[0]


def test_the_same_spawn_call_passes_once_the_callee_is_in_the_commit_or_unedited(spawn_repo) -> None:
    assert _gate(spawn_repo, ["pkg/caller.py", "pkg/detached.py"]).passed
    _write(spawn_repo, "pkg/detached.py", _SPAWN_HEAD)
    assert _gate(spawn_repo, ["pkg/caller.py"]).passed
