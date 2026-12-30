"""`import_closure_gate` searches HEAD for importers by module and batch-reads a large candidate set."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Dict, List, Sequence

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_gates
from coordinator_core.ops.ceremony.commit_gates import import_closure_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HEAD_X = "KEEP = 1\n\n\ndef name():\n    return 1\n"
LANDED_X = "KEEP = 1\n"
OVER_LIMIT = commit_gates._IN_PROCESS_READ_MAX + 8


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
        cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def _bytes(value) -> bytes:
    return value.encode("utf-8") if isinstance(value, str) else value


def _repo(tmp_path: Path, head: Dict[str, object]) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for rel, text in head.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(_bytes(text))
    _git(root, "add", "--", ".")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _gate(root: Path, head: Dict[str, object], changed: Dict[str, str]):
    landed = {**head, **changed}
    return import_closure_gate(
        root, list(changed), lambda rel: _bytes(landed[rel]) if rel in landed else None
    )


@pytest.fixture(autouse=True)
def fresh_parse_cache():
    commit_gates._parse_cache.clear()
    yield
    commit_gates._parse_cache.clear()


@pytest.fixture
def git_calls(monkeypatch):
    calls: List[tuple] = []
    real = commit_gates.run_git

    def counting(args, **kwargs):
        calls.append((list(args), kwargs.get("input") or b""))
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", counting)
    return calls


@pytest.fixture
def reads(monkeypatch):
    seen: Dict[str, list] = {"objects": [], "spines": []}
    real_object, real_spine = commit_gates.read_object, commit_gates.read_tree_spine

    def spy_object(common, sha):
        seen["objects"].append(sha)
        return real_object(common, sha)

    def spy_spine(root, paths, **kwargs):
        seen["spines"].append(list(paths))
        return real_spine(root, paths, **kwargs)

    monkeypatch.setattr(commit_gates, "read_object", spy_object)
    monkeypatch.setattr(commit_gates, "read_tree_spine", spy_spine)
    return seen


def _verbs(calls: Sequence[tuple]) -> List[str]:
    return [args[0] for args, _input in calls]


def _sha(root: Path, rel: str) -> str:
    return _git(root, "rev-parse", f"HEAD:{rel}").strip()


def test_a_test_file_dropping_import_re_reads_no_unrelated_blob(tmp_path, git_calls, reads):
    head = {
        "pkg/__init__.py": "",
        "pkg/test_thing.py": "import re\n\n\ndef test_a():\n    assert re\n",
        **{f"filler/m{i}.py": f"import re\n\n\ndef run_{i}():\n    return re\n" for i in range(300)},
    }
    root = _repo(tmp_path, head)
    out = _gate(root, head, {"pkg/test_thing.py": "def test_a():\n    assert 1\n"})
    assert out.passed and out.diagnostics == [], out.diagnostics
    assert _verbs(git_calls) == ["grep"]
    assert not {_sha(root, f"filler/m{i}.py") for i in range(300)} & set(reads["objects"])
    assert reads["spines"] == [["pkg/test_thing.py"]]


def _large(importer: str) -> Dict[str, object]:
    return {
        "pkg/__init__.py": "",
        "pkg/x.py": HEAD_X,
        **{f"users/d{i % 5}/u{i}.py": importer + f"V = {i}\n" for i in range(OVER_LIMIT)},
    }


def test_a_large_candidate_set_is_one_grep_and_one_batch_read(tmp_path, git_calls, reads):
    head = _large("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    out = _gate(root, head, {"pkg/x.py": LANDED_X})
    assert not out.passed and len(out.diagnostics) == OVER_LIMIT, out.diagnostics
    assert _verbs(git_calls) == ["grep", "cat-file"]
    assert git_calls[1][0] == ["cat-file", "--batch"]
    assert reads["spines"] == [["pkg/x.py"]]
    users = {_sha(root, rel) for rel in head if rel.startswith("users/")}
    assert not users & set(reads["objects"])


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "missing", "not-a-blob", "short", "extra"])
def test_a_bad_batch_read_leaves_the_gate_undecided(tmp_path, monkeypatch, failure):
    head = _large("from pkg.x import name\n")
    root = _repo(tmp_path, head)
    real = commit_gates.run_git

    def mangled(args, **kwargs):
        res = real(args, **kwargs)
        if args[0] != "cat-file":
            return res
        out = res.stdout_bytes
        if failure in ("nonzero", "timeout"):
            return GitResult(returncode=-1 if failure == "timeout" else 128, stdout="", stderr="boom",
                             timed_out=failure == "timeout")
        if failure == "missing":
            return res._replace(stdout_bytes=b"HEAD:users/d0/u0.py missing\n")
        if failure == "not-a-blob":
            return res._replace(stdout_bytes=out.replace(b" blob ", b" tree ", 1))
        if failure == "short":
            return res._replace(stdout_bytes=out[:-5])
        return res._replace(stdout_bytes=out + b"x\n")

    monkeypatch.setattr(commit_gates, "run_git", mangled)
    out = _gate(root, head, {"pkg/x.py": LANDED_X})
    assert out.passed
    assert len(out.diagnostics) == 1, out.diagnostics
    assert "import_closure_gate: advisory: HEAD could not be read" in out.diagnostics[0]


def test_a_changed_package_init_adds_one_grep_limited_to_the_package(tmp_path, git_calls, reads):
    head = {
        "pkg/__init__.py": HEAD_X,
        "pkg/inner.py": "from . import name\n",
        "pkg/mention.py": "# name only\nimport os\n",
        "elsewhere/relative.py": "from . import name\n",
        "outside.py": "from pkg import name\n",
    }
    root = _repo(tmp_path, head)
    out = _gate(root, head, {"pkg/__init__.py": LANDED_X})
    assert not out.passed
    joined = "\n".join(out.diagnostics)
    assert "pkg/inner.py" in joined and "outside.py" in joined and len(out.diagnostics) == 2, joined
    assert _verbs(git_calls) == ["grep", "grep"]
    assert git_calls[1][0][-2:] == ["--", ":(literal)pkg/"]
    assert _sha(root, "pkg/mention.py") not in reads["objects"]


def test_a_dropped_name_in_a_root_init_spawns_no_grep(tmp_path, git_calls):
    head = {"__init__.py": HEAD_X, "user.py": "import os\n"}
    root = _repo(tmp_path, head)
    assert _gate(root, head, {"__init__.py": LANDED_X}).passed
    assert git_calls == []


def test_one_modules_leaf_is_not_paired_with_anothers_removed_name(tmp_path, monkeypatch):
    head = {
        "pkg/__init__.py": "",
        "pkg/op.py": "def helper():\n    return 1\n",
        "pkg/other.py": "def thing():\n    return 1\n",
        "pkg/user.py": "from pkg.op import keep\n\nthing = 1\n",
    }
    root = _repo(tmp_path, head)
    seen: List[str] = []
    real = commit_gates._parse_cached

    def spy(sha, data):
        seen.append(sha)
        return real(sha, data)

    monkeypatch.setattr(commit_gates, "_parse_cached", spy)
    _gate(root, head, {"pkg/op.py": "K = 1\n", "pkg/other.py": "K = 1\n"})
    assert _sha(root, "pkg/user.py") not in seen


SPELLINGS = {
    "absolute": ("pkg/x.py", "from pkg.x import name\n"),
    "relative": ("pkg/x.py", "from .x import name\n"),
    "from-dot": ("pkg/__init__.py", "from . import name\n"),
    "from-dot-unspaced": ("pkg/__init__.py", "from .import name\n"),
    "from-dot-tab": ("pkg/__init__.py", "from .\timport name\n"),
    "from-dot-continued": ("pkg/__init__.py", "from .\\\nimport name\n"),
    "tab": ("pkg/x.py", "from pkg.x\timport name\n"),
    "two-spaces": ("pkg/x.py", "from pkg.x  import name\n"),
    "space-tab": ("pkg/x.py", "from pkg.x \timport name\n"),
    "formfeed": ("pkg/x.py", "from pkg.x\x0cimport name\n"),
    "continued": ("pkg/x.py", "from pkg.x\\\n    import name\n"),
    "space-continued": ("pkg/x.py", "from pkg.x \\\n    import name\n"),
    "normalized": ("pkg/x.py", "from pkg.x import ｎame\n"),
    "cp932": ("pkg/x.py", "# coding: cp932\nfrom pkg.x import ｎame\n".encode("cp932")),
}


@pytest.mark.parametrize("fillers", [0, OVER_LIMIT], ids=["in-process", "batch"])
@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
def test_every_spelling_of_a_dangling_import_refuses(tmp_path, git_calls, spelling, fillers):
    changed, importer = SPELLINGS[spelling]
    head = {
        "pkg/__init__.py": "",
        changed: HEAD_X,
        "pkg/user.py": importer,
        **{f"pkg/f{i}.py": f"from .x import KEEP\nfrom . import KEEP\nname = {i}\n" for i in range(fillers)},
    }
    root = _repo(tmp_path, head)
    out = _gate(root, head, {changed: LANDED_X})
    assert not out.passed, out.diagnostics
    assert any(d.startswith("pkg/user.py:") for d in out.diagnostics), out.diagnostics
    assert ("cat-file" in _verbs(git_calls)) == bool(fillers)


def test_a_reexported_name_dropped_by_the_changed_module_refuses(tmp_path):
    head = {
        "pkg/__init__.py": "",
        "pkg/impl.py": HEAD_X,
        "pkg/x.py": "from pkg.impl import name\n",
        "pkg/user.py": "from pkg.x import name\n",
    }
    root = _repo(tmp_path, head)
    out = _gate(root, head, {"pkg/x.py": LANDED_X})
    assert not out.passed and any("pkg/user.py" in d for d in out.diagnostics), out.diagnostics
