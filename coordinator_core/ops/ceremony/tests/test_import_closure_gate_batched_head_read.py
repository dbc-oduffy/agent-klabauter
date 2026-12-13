"""`import_closure_gate` reads HEAD's `.py` blobs with one `git grep -l` plus one `git cat-file --batch`.

Pins a constant git spawn count over tree size, HEAD (not worktree) bytes, fail-closed on a failed read,
and the end-to-end gate cost on a 10,414-`.py` / 85,527-entry tree.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Dict, List

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.ops.ceremony import commit_gates
from coordinator_core.ops.ceremony.commit_gates import import_closure_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HEAD_X = "KEEP = 1\n\n\ndef name():\n    return 1\n"
LANDED_X = "KEEP = 1\n"
IMPORTER = "from pkg.x import name\n"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def build_repo(tmp_path: Path, n_py: int, n_other: int = 0, importer_every: int = 0) -> Path:
    """A repo whose HEAD holds `pkg/x.py`, `pkg/y.py` (importer), `n_py` filler `.py` and `n_other` other entries.

    Built with one `git fast-import`, so the worktree stays empty; every `importer_every`-th filler imports `name`."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    chunks: List[bytes] = [b"blob\nmark :1\ndata 0\n\n"]

    def blob(mark: int, text: str) -> None:
        data = text.encode("utf-8")
        chunks.append(b"blob\nmark :%d\ndata %d\n%s\n" % (mark, len(data), data))

    blob(2, HEAD_X)
    blob(3, IMPORTER)
    entries = [(100644, ":2", "pkg/x.py"), (100644, ":3", "pkg/y.py"), (100644, ":1", "pkg/__init__.py")]
    for i in range(n_py):
        text = IMPORTER + f"VALUE_{i} = {i}\n" if importer_every and i % importer_every == 0 else f"VALUE_{i} = {i}\n"
        blob(10 + i, text)
        entries.append((100644, f":{10 + i}", f"filler/d{i % 97}/m{i}.py"))
    for i in range(n_other):
        entries.append((100644, ":1", f"other/d{i % 211}/f{i}.txt"))
    body = b"".join(b"M %d %s %s\n" % (mode, mark.encode(), path.encode()) for mode, mark, path in entries)
    msg = b"seed"
    chunks.append(
        b"commit refs/heads/tip\ncommitter t <t@t.example> 1700000000 +0000\ndata %d\n%s\n%s\n" % (len(msg), msg, body)
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=str(root), input=b"".join(chunks), check=True,
        capture_output=True, **no_console_creationflags(),
    )
    _git(root, "symbolic-ref", "HEAD", "refs/heads/tip")
    return root


def _landed_reader(landed: Dict[str, str]):
    return lambda rel: (landed[rel].encode("utf-8") if rel in landed else None)


def _gate(root: Path):
    landed = {"pkg/__init__.py": "", "pkg/x.py": LANDED_X, "pkg/y.py": IMPORTER}
    return import_closure_gate(root, ["pkg/x.py"], _landed_reader(landed))


@pytest.fixture
def spawns(monkeypatch):
    calls: List[List[str]] = []
    real = commit_gates.run_git

    def counting(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", counting)
    return calls


def test_git_spawn_count_is_constant_over_tree_size(tmp_path, spawns):
    small = build_repo(tmp_path / "s", n_py=5)
    large = build_repo(tmp_path / "l", n_py=1500, n_other=3000, importer_every=300)
    out_small = _gate(small)
    small_calls = [c[0] for c in spawns]
    spawns.clear()
    out_large = _gate(large)
    large_calls = [c[0] for c in spawns]
    assert not out_small.passed and not out_large.passed
    assert small_calls == large_calls == ["grep", "cat-file"]
    assert any("filler/d0/m0.py" in d for d in out_large.diagnostics)


def test_importer_bytes_are_head_blobs_not_the_worktree(tmp_path):
    root = build_repo(tmp_path, n_py=3)
    _git(root, "reset", "-q")
    (root / "pkg").mkdir()
    (root / "pkg/y.py").write_text("OTHER = 1\n", encoding="utf-8")
    commit = _git(root, "rev-parse", "HEAD").strip()
    paths = commit_gates._head_py_matching(root, [b"name"], commit)
    assert "pkg/y.py" in paths
    data = commit_gates._read_head_blobs(root, paths, commit)
    for rel in paths:
        assert data[rel] == _git(root, "cat-file", "blob", f"HEAD:{rel}").encode("utf-8")
    assert data["pkg/y.py"] == IMPORTER.encode("utf-8")
    out = _gate(root)
    assert not out.passed and any("pkg/y.py" in d for d in out.diagnostics)


@pytest.mark.parametrize("verb", ["grep", "cat-file"])
@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_a_failed_head_read_refuses(tmp_path, monkeypatch, verb, failure):
    root = build_repo(tmp_path, n_py=3)
    real = commit_gates.run_git

    def failing(args, **kwargs):
        if args[0] == verb:
            return GitResult(returncode=-1 if failure == "timeout" else 128, stdout="", stderr="boom",
                             timed_out=failure == "timeout")
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", failing)
    out = _gate(root)
    assert not out.passed
    assert any("HEAD could not be read" in d and verb in d for d in out.diagnostics), out.diagnostics


@pytest.mark.parametrize("mangle", ["truncate", "missing", "surplus"])
def test_a_short_missing_or_surplus_cat_file_reply_refuses(tmp_path, monkeypatch, mangle):
    root = build_repo(tmp_path, n_py=3)
    real = commit_gates.run_git

    def mangled(args, **kwargs):
        res = real(args, **kwargs)
        if args[0] != "cat-file":
            return res
        out = res.stdout_bytes
        if mangle == "truncate":
            out = out[:-5]
        elif mangle == "missing":
            first = out.split(b"\n", 1)[0].split(b" ")[0]
            out = first + b" missing\n"
        else:
            out += b"extra\n"
        return res._replace(stdout_bytes=out)

    monkeypatch.setattr(commit_gates, "run_git", mangled)
    out = _gate(root)
    assert not out.passed
    assert any("HEAD could not be read" in d for d in out.diagnostics), out.diagnostics


def _replace_ref(root: Path, kind: str) -> None:
    if kind == "blob":
        other = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=str(root), input=b"OTHER = 1\n", check=True,
            capture_output=True, **no_console_creationflags(),
        ).stdout.decode().strip()
        _git(root, "replace", _git(root, "rev-parse", "HEAD:pkg/y.py").strip(), other)
    else:
        listing = _git(root, "ls-tree", "HEAD:pkg")
        kept = "".join(line + "\n" for line in listing.splitlines() if not line.endswith("\ty.py"))
        new_tree = subprocess.run(
            ["git", "mktree"], cwd=str(root), input=kept.encode(), check=True,
            capture_output=True, **no_console_creationflags(),
        ).stdout.decode().strip()
        _git(root, "replace", _git(root, "rev-parse", "HEAD:pkg").strip(), new_tree)


@pytest.mark.parametrize("kind", ["blob", "tree"])
def test_replace_refs_do_not_hide_the_literal_importer(tmp_path, kind):
    root = build_repo(tmp_path, n_py=3)
    _replace_ref(root, kind)
    out = _gate(root)
    assert not out.passed and any("pkg/y.py" in d for d in out.diagnostics), out.diagnostics


@pytest.mark.parametrize("verb", ["grep", "cat-file"])
def test_both_head_reads_suppress_replace_objects(tmp_path, monkeypatch, verb):
    root = build_repo(tmp_path, n_py=3)
    seen: Dict[str, object] = {}
    real = commit_gates.run_git

    def spy(args, **kwargs):
        seen[args[0]] = (kwargs.get("env") or {}).get("GIT_NO_REPLACE_OBJECTS")
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", spy)
    _gate(root)
    assert seen[verb] == "1"


@pytest.mark.parametrize("bad", [b"HEAD:pkg/y.py", b"pkg/y.py\0", b"HEAD:a\nb.py\0"])
def test_a_malformed_grep_record_refuses(tmp_path, monkeypatch, bad):
    root = build_repo(tmp_path, n_py=3)
    real = commit_gates.run_git

    def mangled(args, **kwargs):
        res = real(args, **kwargs)
        return res._replace(stdout_bytes=b"HEAD:pkg/y.py\0" + bad) if args[0] == "grep" else res

    monkeypatch.setattr(commit_gates, "run_git", mangled)
    out = _gate(root)
    assert not out.passed
    assert any("HEAD could not be read" in d for d in out.diagnostics), out.diagnostics


def _stdin_git(root: Path, args: List[str], data: bytes) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), input=data,
        check=True, capture_output=True, **no_console_creationflags(),
    ).stdout.decode().strip()


def _commit_with_other_importer(root: Path) -> str:
    """A commit whose `pkg/y.py` no longer imports `name`."""
    blob = _stdin_git(root, ["hash-object", "-w", "--stdin"], b"OTHER = 1\n")
    pkg = _stdin_git(root, ["mktree"], f"100644 blob {blob}\ty.py\n".encode())
    top = _stdin_git(root, ["mktree"], f"040000 tree {pkg}\tpkg\n".encode())
    return _stdin_git(root, ["commit-tree", top, "-m", "moved"], b"")


def test_grep_and_cat_file_read_one_head_commit_when_the_ref_moves_between_them(tmp_path, monkeypatch, spawns):
    root = build_repo(tmp_path, n_py=3)
    original = _git(root, "rev-parse", "HEAD").strip()
    moved = _commit_with_other_importer(root)
    real = commit_gates.run_git
    calls: List[List[str]] = []

    def moving(args, **kwargs):
        res = real(args, **kwargs)
        calls.append(list(args))
        if args[0] == "grep":
            _git(root, "update-ref", "refs/heads/tip", moved)
        return res

    monkeypatch.setattr(commit_gates, "run_git", moving)
    out = _gate(root)
    assert _git(root, "rev-parse", "HEAD").strip() == moved
    assert not out.passed and any("pkg/y.py" in d for d in out.diagnostics), out.diagnostics
    assert [c[0] for c in calls] == ["grep", "cat-file"]
    assert original in calls[0] and "HEAD" not in calls[0]


def test_an_unresolvable_head_refuses(tmp_path, monkeypatch):
    root = build_repo(tmp_path, n_py=3)
    monkeypatch.setattr(commit_gates, "head_sha", lambda *a, **k: None)
    out = _gate(root)
    assert not out.passed
    assert any("HEAD could not be read" in d and "does not resolve" in d for d in out.diagnostics), out.diagnostics


def test_a_clean_head_with_no_dangling_importer_still_passes(tmp_path):
    root = build_repo(tmp_path, n_py=3)
    landed = {"pkg/__init__.py": "", "pkg/x.py": HEAD_X + "\nMORE = 2\n", "pkg/y.py": IMPORTER}
    assert import_closure_gate(root, ["pkg/x.py"], _landed_reader(landed)).passed


def test_gate_cost_on_the_10k_py_tree_is_two_spawns_under_500ms(tmp_path, spawns):
    root = build_repo(tmp_path, n_py=10414, n_other=85527 - 10414 - 3, importer_every=2000)
    entries = _git(root, "ls-tree", "-r", "--full-tree", "HEAD").count("\n")
    assert entries == 85527
    walls: List[float] = []
    for _ in range(3):
        spawns.clear()
        started = time.perf_counter()
        out = _gate(root)
        walls.append(time.perf_counter() - started)
        assert not out.passed and [c[0] for c in spawns] == ["grep", "cat-file"]
    assert min(walls) < 0.5, walls
