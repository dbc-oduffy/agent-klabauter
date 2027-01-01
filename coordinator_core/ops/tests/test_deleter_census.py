"""deleter_census: a new delete or move fails the scan until it is registered."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import deleter_census

_EXEMPT = {"class": "exempt", "reason": "own temp file"}


def _tree(root: Path, files: dict[str, str], registry: dict) -> int:
    for rel, body in {**files, deleter_census.REGISTRY_REL: json.dumps(registry)}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return deleter_census.main(["--root", str(root)])


def test_a_new_module_calling_rmtree_fails(tmp_path: Path) -> None:
    files = {"coordinator_core/new.py": "import shutil\ndef sweep(p):\n    shutil.rmtree(p)\n"}
    assert _tree(tmp_path, files, {}) == 1
    assert _tree(tmp_path, files, {"coordinator_core/new.py::sweep": _EXEMPT}) == 0


def test_a_new_deleting_function_in_an_exempt_module_fails(tmp_path: Path) -> None:
    files = {"coordinator_core/m.py": "import os\ndef a(p):\n    os.unlink(p)\ndef b(p):\n    os.rmdir(p)\n"}
    assert _tree(tmp_path, files, {"coordinator_core/m.py::a": _EXEMPT}) == 1


@pytest.mark.parametrize(
    "call",
    [
        "shutil.move(p, q)",
        "os.remove(p)",
        "os.rename(p, q)",
        "os.replace(p, q)",
        "p.unlink(missing_ok=True)",
        "p.rename(q)",
        "p.replace(q)",
        "run(['git', 'rm', '-q', p])",
        "_git('worktree', 'remove', p)",
    ],
)
def test_each_primitive_is_found(tmp_path: Path, call: str) -> None:
    files = {"coordinator/bin/x-y.py": f"import os, shutil\ndef f(p, q):\n    {call}\n"}
    _tree(tmp_path, files, {})
    assert list(deleter_census.census(tmp_path)) == ["coordinator/bin/x-y.py::f"]


def test_lookalikes_are_not_deletes(tmp_path: Path) -> None:
    body = (
        "import dataclasses\n"
        "def f(s, d, items):\n"
        "    s.replace('a', 'b'); d.replace(tzinfo=None); dataclasses.replace(d, x=1); items.remove(s)\n"
    )
    _tree(tmp_path, {"coordinator_core/x.py": body}, {})
    assert deleter_census.census(tmp_path) == {}


def test_imported_helpers_are_followed_into_benchmarks_but_tests_are_not_callers(tmp_path: Path) -> None:
    files = {
        "coordinator_core/benchmarks/clone.py": "import shutil\ndef drop(p):\n    shutil.rmtree(p)\n",
        "coordinator_core/ops/caller.py": "from coordinator_core.benchmarks.clone import drop\ndef go(x):\n    drop(x)\n",
        "coordinator_core/ops/tests/test_z.py": "import os\ndef t(p):\n    os.remove(p)\n",
    }
    _tree(tmp_path, files, {})
    assert list(deleter_census.census(tmp_path)) == ["coordinator_core/ops/caller.py::go"]


@pytest.mark.parametrize(
    "registry",
    [
        {"coordinator_core/m.py::a": {"class": "exempt"}},
        {"coordinator_core/m.py::a": {"class": "other"}},
        {"coordinator_core/m.py::a": _EXEMPT, "coordinator_core/m.py::gone": _EXEMPT},
        {"coordinator_core/*": _EXEMPT},
    ],
)
def test_bad_registry_entries_fail(tmp_path: Path, registry: dict) -> None:
    files = {"coordinator_core/m.py": "import os\ndef a(p):\n    os.unlink(p)\n"}
    assert _tree(tmp_path, files, registry) == 1


def test_a_tuple_of_outcomes_is_not_a_git_command(tmp_path: Path) -> None:
    files = {"coordinator_core/x.py": "def f(s):\n    return s in ('clean', 'halted')\n"}
    _tree(tmp_path, files, {})
    assert deleter_census.census(tmp_path) == {}


def test_a_primitive_passed_as_a_value_counts(tmp_path: Path) -> None:
    files = {"coordinator_core/x.py": "import shutil\ndef f(p, run):\n    run(shutil.rmtree, p)\n"}
    _tree(tmp_path, files, {})
    assert list(deleter_census.census(tmp_path)) == ["coordinator_core/x.py::f"]


def test_a_removal_helper_is_followed_through_a_second_helper(tmp_path: Path) -> None:
    body = (
        "import shutil\n"
        "def _rmtree(p):\n    shutil.rmtree(p)\n"
        "def remove_dir(p):\n    _rmtree(p)\n"
        "def sweep():\n    remove_dir('x')\n"
    )
    _tree(tmp_path, {"coordinator_core/x.py": body}, {})
    assert list(deleter_census.census(tmp_path)) == [
        f"coordinator_core/x.py::{name}" for name in ("_rmtree", "remove_dir", "sweep")
    ]
