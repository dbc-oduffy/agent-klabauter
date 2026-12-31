"""`import_closure_gate` does work proportional to the commit: tight importer prefilter, sha-keyed parse cache.

A commit removing no name spawns no git process; a removal spawns one `git grep -l` and parses only the
changed module and the importers whose bytes name the removed name and the module's leaf token; a second
call over the same HEAD parses nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Dict, List

import pytest

from coordinator_core.ops.ceremony import commit_gates
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony.commit_gates import import_closure_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HEAD_MOD = "KEEP = 1\n\n\ndef gone_name():\n    return 1\n"
LANDED_REMOVED = "KEEP = 1\n"
LANDED_ADDED = HEAD_MOD + "\n\ndef extra():\n    return 2\n"
IMPORTER = "from pkg.stage_mod import gone_name\n"
NFKC_IMPORTER = "# é\nfrom pkg.stage_mod import ｇone_name\n"
NAME_ONLY = "from other.mod import gone_name\n"
TOKEN_ONLY = "import pkg.stage_mod\n"
FILLER = "import os\nVALUE = 1\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    files = {
        "pkg/__init__.py": "", "pkg/stage_mod.py": HEAD_MOD, "pkg/user.py": IMPORTER,
        "pkg/nfkc_user.py": NFKC_IMPORTER, "pkg/name_only.py": NAME_ONLY, "pkg/token_only.py": TOKEN_ONLY,
        **{f"filler/m{i}.py": FILLER for i in range(20)},
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture(autouse=True)
def fresh_parse_cache():
    commit_gates._parse_cache.clear()
    yield
    commit_gates._parse_cache.clear()


@pytest.fixture
def spawns(monkeypatch) -> List[List[str]]:
    calls: List[List[str]] = []
    real = commit_gates.run_git

    def counting(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", counting)
    return calls


@pytest.fixture
def parsed(monkeypatch) -> List[bytes]:
    seen: List[bytes] = []
    real = commit_gates.ast.parse

    def spy(source, *args, **kwargs):
        seen.append(bytes(source) if not isinstance(source, str) else source.encode("utf-8"))
        return real(source, *args, **kwargs)

    monkeypatch.setattr(commit_gates.ast, "parse", spy)
    return seen


def _gate(root: Path, landed_text: str):
    landed: Dict[str, str] = {
        "pkg/__init__.py": "", "pkg/stage_mod.py": landed_text, "pkg/user.py": IMPORTER,
        "pkg/nfkc_user.py": NFKC_IMPORTER, "pkg/name_only.py": NAME_ONLY, "pkg/token_only.py": TOKEN_ONLY,
    }
    return import_closure_gate(root, ["pkg/stage_mod.py"], lambda rel: landed[rel].encode("utf-8") if rel in landed else None)


def test_a_commit_removing_no_name_spawns_no_git_and_parses_each_candidate_once(repo, spawns, parsed):
    out = _gate(repo, LANDED_ADDED)
    assert out.passed and out.diagnostics == [], out.diagnostics
    assert spawns == []
    assert sorted(parsed) == sorted([HEAD_MOD.encode(), LANDED_ADDED.encode()])


def test_a_removal_parses_only_the_changed_module_and_importers_naming_the_name_and_the_module_token(repo, spawns, parsed):
    out = _gate(repo, LANDED_REMOVED)
    assert not out.passed
    assert any("pkg/user.py" in d and "gone_name" in d for d in out.diagnostics), out.diagnostics
    assert any("pkg/nfkc_user.py" in d for d in out.diagnostics), out.diagnostics
    assert not any("name_only" in d or "token_only" in d for d in out.diagnostics)
    assert [c[0] for c in spawns] == ["grep"]
    assert sorted(parsed) == sorted([
        HEAD_MOD.encode(), LANDED_REMOVED.encode(), IMPORTER.encode(), NFKC_IMPORTER.encode("utf-8"),
    ])
    assert len(parsed) == len(set(parsed))


def test_a_second_call_over_the_same_head_parses_nothing(repo, parsed):
    first = _gate(repo, LANDED_REMOVED)
    parsed.clear()
    second = _gate(repo, LANDED_REMOVED)
    assert parsed == []
    assert first.diagnostics == second.diagnostics and not second.passed


def test_the_parse_cache_is_keyed_by_blob_sha_and_bounded(monkeypatch):
    assert commit_gates._blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"
    monkeypatch.setattr(commit_gates, "_PARSE_CACHE_MAX", 2)
    for i in range(5):
        data = f"V{i} = {i}\n".encode()
        commit_gates._parse_cached(commit_gates._blob_sha(data), data)
    assert len(commit_gates._parse_cache) == 2
    assert commit_gates._parse_cached("deadbeef", b"def (:\n") is None
