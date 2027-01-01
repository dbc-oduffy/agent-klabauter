"""`import_closure_gate` on a large packed repo with delta chains, modelling the v7 landing.

HEAD holds 5,000+ similar `.py` blobs repacked into delta chains. The landing removes a test function
(`test_fifa_v5_writer_preserves_vertex_columns`) and an imported name (`table_file_name` from
`targets.py`). The importer search is one `git grep -l` candidate filter plus one `git cat-file`: a
dangling importer still refuses, a valid removal passes, a failed or unreadable HEAD read refuses with the
"could not be read" diagnostic, the peer index is never touched, and the gate stays under the 500ms bar.
"""

from __future__ import annotations

import importlib.util
import os
import struct
import subprocess
import time
from pathlib import Path
from typing import Dict, List

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.git.run import GitResult
from coordinator_core.ops.ceremony import commit_gates
from coordinator_core.ops.ceremony.commit_gates import import_closure_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

N_PY = 5200
BAR_SECS = 0.5
TEST_DEF = "test_fifa_v5_writer_preserves_vertex_columns"
HELPERS = "def table_file_name():\n    return 'a'\n\n\ndef other():\n    return 1\n"
TARGETS_HEAD = "from pkg.helpers import table_file_name, other\n\n\ndef run():\n    return other()\n"
TARGETS_LANDED = "from pkg.helpers import other\n\n\ndef run():\n    return other()\n"
TESTS_HEAD = f"def test_a():\n    assert 1\n\n\ndef {TEST_DEF}():\n    assert 1\n"
TESTS_LANDED = "def test_a():\n    assert 1\n"
FILLER_BODY = "".join(f"# shared padding line {k} for delta compression\n" for k in range(60))
PEER_FILE = "state/warp/ask-peer/halted.json"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout


def _build(tmp_path: Path, dangling: str = "") -> Path:
    """A repo whose HEAD is `N_PY` delta-chained filler `.py` blobs plus the v7 module set.

    `dangling` adds one unchanged importer of the removed names: `"import"` of `table_file_name`
    from `pkg.targets`, or `"test"` of the removed test function."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    chunks: List[bytes] = []
    entries: List[tuple] = []

    def blob(mark: int, path: str, text: str | bytes) -> None:
        data = text.encode("utf-8") if isinstance(text, str) else text
        chunks.append(b"blob\nmark :%d\ndata %d\n%s\n" % (mark, len(data), data))
        entries.append((mark, path))

    blob(1, "pkg/__init__.py", "")
    blob(2, "pkg/helpers.py", HELPERS)
    blob(3, "pkg/targets.py", TARGETS_HEAD)
    blob(4, "pkg/test_likeness_target_delivery.py", TESTS_HEAD)
    blob(5, PEER_FILE, "{}\n")
    if dangling == "import":
        blob(6, "pkg/consumer.py", "from pkg.targets import table_file_name\n")
    elif dangling == "test":
        blob(6, "pkg/consumer.py", f"from pkg.test_likeness_target_delivery import {TEST_DEF}\n")
    elif dangling == "normalized":
        blob(6, "pkg/consumer.py", "from pkg.targets import (\n    ｔable_file_name as alias,\n)\n")
    elif dangling == "encoded":
        blob(6, "pkg/consumer.py", "# coding: cp932\nfrom pkg.targets import ｔable_file_name\n".encode("cp932"))
    for i in range(N_PY):
        decoy = "from unrelated.mod import table_file_name\n" if i % 1000 == 0 else ""
        blob(100 + i, f"filler/d{i % 53}/m{i}.py", f"import os\n{decoy}VALUE_{i} = {i}\n{FILLER_BODY}")
    body = b"".join(b"M 100644 :%d %s\n" % (mark, path.encode()) for mark, path in entries)
    msg = b"seed"
    chunks.append(b"commit refs/heads/tip\ncommitter t <t@t.example> 1700000000 +0000\ndata %d\n%s\n%s\n" % (len(msg), msg, body))
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=str(root), input=b"".join(chunks), check=True,
        capture_output=True, **no_console_creationflags(),
    )
    _git(root, "symbolic-ref", "HEAD", "refs/heads/tip")
    _git(root, "repack", "-adf", "--depth=50", "--window=100")
    _git(root, "read-tree", "HEAD")
    return root


def _delta_chained_objects(root: Path) -> int:
    pack = next((root / ".git" / "objects" / "pack").glob("*.idx"))
    verbose = _git(root, "verify-pack", "-v", str(pack)).splitlines()
    return sum(1 for line in verbose if len(line.split()) == 7)


def _landed(root: Path) -> Dict[str, str]:
    return {
        "pkg/__init__.py": "",
        "pkg/helpers.py": HELPERS,
        "pkg/targets.py": TARGETS_LANDED,
        "pkg/test_likeness_target_delivery.py": TESTS_LANDED,
        "pkg/consumer.py": (root / "pkg" / "consumer.py").read_text(encoding="utf-8") if (root / "pkg" / "consumer.py").exists() else "",
    }


def _gate(root: Path, importer_text: str = ""):
    landed = _landed(root)
    if importer_text:
        landed["pkg/consumer.py"] = importer_text
    reader = lambda rel: (landed[rel].encode("utf-8") if rel in landed else None)  # noqa: E731
    return import_closure_gate(root, ["pkg/targets.py", "pkg/test_likeness_target_delivery.py"], reader)


@pytest.fixture
def spawns(monkeypatch):
    calls: List[List[str]] = []
    real = commit_gates.run_git

    def counting(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", counting)
    return calls


def _stage_peer_deletion(root: Path) -> bytes:
    _git(root, "rm", "-q", "--cached", "--", PEER_FILE)
    return (root / ".git" / "index").read_bytes()


def test_the_fixture_is_a_large_delta_chained_pack(tmp_path):
    root = _build(tmp_path)
    assert int(_git(root, "rev-list", "--count", "HEAD").strip()) == 1
    assert len(_git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", "filler").splitlines()) == N_PY
    assert _delta_chained_objects(root) >= 1000


def test_a_valid_v7_removal_passes_on_the_large_packed_repo(tmp_path, spawns):
    root = _build(tmp_path)
    index_before = _stage_peer_deletion(root)
    out = _gate(root)
    assert out.passed and out.diagnostics == [], out.diagnostics
    assert [c[0] for c in spawns] == ["grep"]
    assert (root / ".git" / "index").read_bytes() == index_before


@pytest.mark.parametrize("kind", ["import", "test", "normalized", "encoded"])
def test_a_removal_leaving_a_dangling_import_still_refuses(tmp_path, spawns, kind):
    root = _build(tmp_path, dangling=kind)
    index_before = _stage_peer_deletion(root)
    out = _gate(root)
    assert not out.passed
    removed = TEST_DEF if kind == "test" else "table_file_name"
    assert any("pkg/consumer.py" in d and removed in d for d in out.diagnostics), out.diagnostics
    assert [c[0] for c in spawns] == ["grep"]
    assert (root / ".git" / "index").read_bytes() == index_before


def test_a_decoy_importer_of_another_module_is_a_candidate_but_never_dangling(tmp_path, spawns):
    root = _build(tmp_path)
    out = _gate(root)
    assert out.passed, out.diagnostics
    commit = _git(root, "rev-parse", "HEAD").strip()
    candidates = commit_gates._head_py_matching(root, [b"table_file_name"], commit)
    decoys = [p for p in candidates if p.startswith("filler/")]
    assert len(decoys) == 6 and len(candidates) < N_PY // 100


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_a_forced_grep_error_refuses_with_the_undecided_diagnostic(tmp_path, monkeypatch, failure):
    root = _build(tmp_path)
    real = commit_gates.run_git

    def failing(args, **kwargs):
        if args[0] == "grep":
            return GitResult(returncode=-1 if failure == "timeout" else 128, stdout="", stderr="boom", timed_out=failure == "timeout")
        return real(args, **kwargs)

    monkeypatch.setattr(commit_gates, "run_git", failing)
    out = _gate(root)
    assert out.passed
    assert any("import_closure_gate: advisory: HEAD could not be read" in d and "not checked against unchanged importers" in d for d in out.diagnostics), out.diagnostics


def test_an_unreadable_head_refuses_with_the_undecided_diagnostic(tmp_path, monkeypatch):
    root = _build(tmp_path)
    monkeypatch.setattr(commit_gates, "head_sha", lambda *a, **k: None)
    out = _gate(root)
    assert out.passed
    assert any("import_closure_gate: advisory: HEAD could not be read" in d and "does not resolve" in d for d in out.diagnostics), out.diagnostics


@pytest.mark.parametrize("failure", ["tree", "original", "candidate"])
def test_unreadable_objects_leave_the_gate_undecided(tmp_path, monkeypatch, failure):
    root = _build(tmp_path, dangling="import")
    if failure == "tree":
        monkeypatch.setattr(commit_gates, "read_tree_spine", lambda *a, **k: None)
    elif failure == "original":
        unreadable = _git(root, "rev-parse", "HEAD:pkg/targets.py").strip()
        read_object = commit_gates.read_object
        monkeypatch.setattr(
            commit_gates, "read_object",
            lambda common, sha: None if sha == unreadable else read_object(common, sha),
        )
    else:
        unreadable = _git(root, "rev-parse", "HEAD:pkg/consumer.py").strip()
        read_object = commit_gates.read_object
        monkeypatch.setattr(
            commit_gates, "read_object",
            lambda common, sha: None if sha == unreadable else read_object(common, sha),
        )
    out = _gate(root)
    assert out.passed
    assert any("import_closure_gate: advisory: HEAD could not be read" in d for d in out.diagnostics), out.diagnostics


def test_non_dry_scoped_v7_commit_preserves_peer_index_entries(tmp_path, monkeypatch, capsys):
    from coordinator_core.git.index_write import _entry_name, _walk_entries
    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.session import core as session_core

    root = _build(tmp_path)
    _stage_peer_deletion(root)
    paths = ["pkg/targets.py", "pkg/test_likeness_target_delivery.py", "pkg/third.py"]
    owned = {path.encode() for path in paths}

    def peer_entries():
        raw = (root / ".git" / "index").read_bytes()
        version, count = struct.unpack_from(">II", raw, 4)
        assert version == 2
        starts, end = _walk_entries(raw, count)
        return {
            _entry_name(raw, start): raw[start:stop]
            for start, stop in zip(starts, [*starts[1:], end])
            if _entry_name(raw, start) not in owned
        }

    peer_entries_before = peer_entries()
    for rel, content in zip(paths, [TARGETS_LANDED, TESTS_LANDED, "VALUE = 1\n"]):
        path = root / rel
        path.parent.mkdir(exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    with fixture_settings_home(tmp_path):
        monkeypatch.chdir(root)
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "packed-gate-fixture")
        session_core.init("packed-gate-fixture", cwd=str(root))
        script = Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "coordinator-safe-commit.py"
        spec = importlib.util.spec_from_file_location("packed_gate_safe_commit_cli", script)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        cli._bootstrap_engine()
        import cc_invoke

        def dispatch(op, params, worktree_root, *args, **kwargs):
            assert op == "ceremony.commit_v2"
            assert Path(worktree_root).resolve() == root.resolve()
            assert params["paths"] == paths
            return commit_v2._handler(params, repo_root=root / ".git")

        monkeypatch.setattr(cc_invoke, "cc_invoke", dispatch)
        head_before = _git(root, "rev-parse", "HEAD")
        index_before = (root / ".git" / "index").read_bytes()
        worktree_before = [(root / path).read_bytes() for path in paths]
        cli.main(["--dry-run", "--gate-check", "packed import-closure fixture", "--", *paths])
        assert "GATES PASSED" in capsys.readouterr().err
        assert _git(root, "rev-parse", "HEAD") == head_before
        assert (root / ".git" / "index").read_bytes() == index_before
        assert [(root / path).read_bytes() for path in paths] == worktree_before
        cli.main(["packed import-closure fixture", "--", *paths])
        output = capsys.readouterr()
        assert "committed sha=" in output.out or "committed sha=" in output.err
    assert set(_git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()) == set(paths)
    assert _git(root, "diff", "--cached", "--name-only", "--diff-filter=D").splitlines() == [PEER_FILE]
    assert peer_entries() == peer_entries_before


def test_gate_phase_on_the_large_packed_repo_is_one_spawn_under_500ms(tmp_path, spawns):
    root = _build(tmp_path, dangling="import")
    walls: List[float] = []
    cpus: List[float] = []
    for _ in range(3):
        spawns.clear()
        wall0, cpu0 = time.perf_counter(), time.process_time()
        child_cpu = []
        if os.name != "nt":
            import resource

            children0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        token = ipc._op_cpu_secs_var.set(child_cpu)
        try:
            out = _gate(root)
        finally:
            ipc._op_cpu_secs_var.reset(token)
        if os.name != "nt":
            children = resource.getrusage(resource.RUSAGE_CHILDREN)
            child_cpu = [children.ru_utime + children.ru_stime - children0.ru_utime - children0.ru_stime]
        walls.append(time.perf_counter() - wall0)
        cpus.append(time.process_time() - cpu0 + sum(child_cpu))
        assert not out.passed and [c[0] for c in spawns] == ["grep"]
    print(f"gate phase on {N_PY} packed .py blobs: spawns={len(spawns)} wall_ms={[round(w * 1000) for w in walls]} process_ms={[round(c * 1000) for c in cpus]}")
    assert len(spawns) == 1
    assert max(cpus) < BAR_SECS, cpus
