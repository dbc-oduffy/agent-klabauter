"""`import_closure_gate` refuses a commit that removes a top-level name a landed-tree file outside the commit imports.

Replays 36e9e459cb: a changed module drops a definition while an unchanged importer still binds it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Dict, Sequence

import pytest

from coordinator_core.ops.ceremony.commit_gates import import_closure_gate
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HEAD_X = "KEEP = 1\n\n\ndef name():\n    return 1\n"
LANDED_X = "KEEP = 1\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), check=True,
        capture_output=True, **no_console_creationflags(),
    )


def _repo(tmp_path: Path, head: Dict[str, str]) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for rel, text in head.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", "--", *head)
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _gate(root: Path, landed: Dict[str, str], changed: Sequence[str]):
    def read(rel: str):
        text = landed.get(rel)
        return None if text is None else text.encode("utf-8")

    return import_closure_gate(root, list(changed), read)


def _head(importer: str) -> Dict[str, str]:
    return {"pkg/__init__.py": "", "pkg/x.py": HEAD_X, "pkg/y.py": importer}


@pytest.mark.parametrize(
    "importer",
    [
        "from pkg.x import name\n",
        "def use():\n    from pkg.x import name\n    return name()\n",
        "from pkg.x import KEEP, name as alias\n",
    ],
    ids=["module-level", "function-local", "aliased"],
)
def test_removing_a_name_an_unchanged_file_imports_is_refused(tmp_path, importer):
    head = _head(importer)
    root = _repo(tmp_path, head)
    out = _gate(root, {**head, "pkg/x.py": LANDED_X}, ["pkg/x.py"])
    assert not out.passed
    joined = "\n".join(out.diagnostics)
    assert "pkg/y.py" in joined and "name" in joined


def test_removing_a_name_nothing_imports_passes(tmp_path):
    head = _head("from pkg.x import KEEP\n")
    root = _repo(tmp_path, head)
    assert _gate(root, {**head, "pkg/x.py": LANDED_X}, ["pkg/x.py"]).passed


def test_a_changed_module_that_keeps_the_name_passes(tmp_path):
    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    landed_x = HEAD_X + "\nOTHER = 2\n"
    assert _gate(root, {**head, "pkg/x.py": landed_x}, ["pkg/x.py"]).passed


def test_an_importer_deleted_by_the_same_commit_passes(tmp_path):
    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    landed = {k: v for k, v in head.items() if k != "pkg/y.py"}
    landed["pkg/x.py"] = LANDED_X
    assert _gate(root, landed, ["pkg/x.py", "pkg/y.py"]).passed


def test_an_unreadable_head_tree_refuses_with_the_undecided_diagnostic(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import commit_gates

    def unreadable(_root, _needles, _commit):
        raise commit_gates._HeadReadError("tree gone")

    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    monkeypatch.setattr(commit_gates, "_head_py_matching", unreadable)
    out = _gate(root, {**head, "pkg/x.py": LANDED_X}, ["pkg/x.py"])
    assert out.passed
    assert any("import_closure_gate: advisory: HEAD could not be read" in d and "tree gone" in d for d in out.diagnostics), out.diagnostics


def test_a_deadline_exceeded_before_the_importer_parses_passes_with_an_advisory(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import commit_gates

    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    monkeypatch.setattr(commit_gates, "_IMPORT_CLOSURE_DEADLINE_SECONDS", -1.0)
    out = _gate(root, {**head, "pkg/x.py": LANDED_X}, ["pkg/x.py"])
    assert out.passed
    assert len(out.diagnostics) == 1 and out.diagnostics[0].startswith("import_closure_gate: advisory: deadline"), out.diagnostics


def test_a_genuine_dangling_import_stays_refused_with_the_default_deadline(tmp_path):
    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    out = _gate(root, {**head, "pkg/x.py": LANDED_X}, ["pkg/x.py"])
    assert not out.passed
    assert not any("advisory" in d for d in out.diagnostics), out.diagnostics


def test_the_importer_landing_in_the_same_commit_without_the_import_passes(tmp_path):
    head = _head("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    landed = {**head, "pkg/x.py": LANDED_X, "pkg/y.py": "from pkg.x import KEEP\n"}
    assert _gate(root, landed, ["pkg/x.py", "pkg/y.py"]).passed
