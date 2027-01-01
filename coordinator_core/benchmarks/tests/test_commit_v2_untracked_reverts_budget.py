"""`ceremony.commit_v2` carrying untracked_paths + supplied_blobs + declared_reverts costs in proportion to
the touched paths, not to the repo's tracked file count: the call lands under 500 ms of process time on a
repo with >=17k tracked files under state/warp.

Timed in-process through the op handler (the body the warm server runs), bracketed over several calls in
one window and divided by N, never a single call's reading.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TRACKED_FILES = 17_000
BUDGET_MS = 500.0
CALLS = 3
UNTRACKED = [f"tests/new_{i}.py" for i in range(3)]
REVERT = "src/reverted.py"


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, check=True, input=stdin,
        **no_console_creationflags(),
    ).stdout.decode("utf-8", "replace").strip()


def _blob(repo: Path, text: str) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8"))


def _build_repo(tmp_path: Path, tag: str) -> tuple:
    repo = tmp_path / tag
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "budget@example.com")
    _git(repo, "config", "user.name", "budget")
    warp = repo / "state" / "warp"
    for i in range(TRACKED_FILES):
        d = warp / f"run-{i % 170:03d}"
        if not d.exists():
            d.mkdir(parents=True)
        (d / f"artifact-{i}.json").write_text(f'{{"i": {i}}}\n', encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    for rel in UNTRACKED:
        (repo / rel).write_text("def test_x():\n    pass\n", encoding="utf-8")
    (repo / REVERT).write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    old = _blob(repo, "VALUE = 1\n")
    for v in (2, 3):
        (repo / REVERT).write_text(f"VALUE = {v}\n", encoding="utf-8")
        _git(repo, "add", "--", REVERT)
        _git(repo, "commit", "-q", "-m", f"bump {v}")
    return repo, old


def _params(old: str, n: int) -> dict:
    return {
        "paths": [REVERT],
        "untracked_paths": list(UNTRACKED),
        "supplied_blobs": {REVERT: old},
        "declared_reverts": [REVERT],
        "message": f"untrack three and revert one ({n})",
    }


def test_untracked_plus_reverts_lands_under_budget_on_a_large_state_warp(tmp_path):
    repo, old = _build_repo(tmp_path, "big")
    for rel in UNTRACKED:
        assert (repo / rel).is_file()

    # The first call pays one-time import cost; it is landed and discarded from the figure.
    warm = commit_v2._handler(_params(old, 0), repo_root=repo / ".git")
    assert warm.get("committed") is True, warm
    assert _git(repo, "ls-files", "--", *UNTRACKED) == ""
    assert all((repo / rel).is_file() for rel in UNTRACKED)

    samples = []
    for n in range(1, CALLS + 1):
        # Restore the pre-call shape: files tracked again, revert target back at the newer blob.
        _git(repo, "add", "--", *UNTRACKED)
        (repo / REVERT).write_text("VALUE = 3\n", encoding="utf-8")
        _git(repo, "add", "--", REVERT)
        _git(repo, "commit", "-q", "-m", f"restore {n}")
        t_wall = time.perf_counter()
        t_cpu = time.process_time()
        reply = commit_v2._handler(_params(old, n), repo_root=repo / ".git")
        samples.append((
            (time.perf_counter() - t_wall) * 1000.0,
            (time.process_time() - t_cpu) * 1000.0,
        ))
        assert reply.get("committed") is True, reply
        assert _git(repo, "ls-files", "--", *UNTRACKED) == ""

    wall = sum(s[0] for s in samples) / len(samples)
    cpu = sum(s[1] for s in samples) / len(samples)
    assert max(wall, cpu) < BUDGET_MS, f"mean wall {wall:.0f} ms, mean cpu {cpu:.0f} ms, samples {samples}"


HEAD_MOD = "KEEP = 1\n\n\ndef helper():\n    return 1\n"
LANDED_MOD = "KEEP = 1\n"
READ_BUDGET = 200


def _small_repo(tmp_path: Path, files: dict) -> Path:
    repo = tmp_path / "small"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "budget@example.com")
    _git(repo, "config", "user.name", "budget")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _closure(repo: Path, changed: str, landed_text: str):
    from coordinator_core.ops.ceremony.commit_gates import import_closure_gate

    return import_closure_gate(
        repo, [changed], lambda rel: landed_text.encode("utf-8") if rel == changed else (
            (repo / rel).read_bytes() if (repo / rel).is_file() else None
        ),
    )


def test_a_declared_revert_of_a_test_module_reads_few_objects_on_a_large_py_tree(tmp_path, monkeypatch):
    from coordinator_core.ops.ceremony import commit_gates

    files = {f"state/warp/run-{i % 170:03d}/mod_{i}.py": f"X = {i}\n" for i in range(TRACKED_FILES)}
    files["tests/test_old.py"] = HEAD_MOD
    repo = _small_repo(tmp_path, files)
    old = _blob(repo, HEAD_MOD)
    reads = []
    real = commit_gates.read_object
    monkeypatch.setattr(commit_gates, "read_object", lambda *a, **k: (reads.append(a[1:]), real(*a, **k))[1])
    out = _closure(repo, "tests/test_old.py", LANDED_MOD)
    assert out.passed, out.diagnostics
    assert old and len(reads) < READ_BUDGET, f"{len(reads)} object reads"


def test_a_dropped_name_in_a_test_module_that_is_still_imported_is_refused(tmp_path):
    repo = _small_repo(tmp_path, {
        "pkg/__init__.py": "", "pkg/test_x.py": HEAD_MOD, "pkg/y.py": "from pkg.test_x import helper\n",
    })
    assert not _closure(repo, "pkg/test_x.py", LANDED_MOD).passed


def test_a_dropped_name_in_a_non_test_module_with_a_far_importer_is_refused(tmp_path):
    repo = _small_repo(tmp_path, {
        "pkg/__init__.py": "", "pkg/x.py": HEAD_MOD,
        "far/away/deep/z.py": "from pkg.x import helper\n",
    })
    out = _closure(repo, "pkg/x.py", LANDED_MOD)
    assert not out.passed
    assert "far/away/deep/z.py" in "\n".join(out.diagnostics)
