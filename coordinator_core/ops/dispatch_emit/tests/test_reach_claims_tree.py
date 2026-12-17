"""judge_reach_claims: verdicts over a real tmp git tree, each unreachable case paired with a wired twin."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_deadline
from coordinator_core.ops.dispatch_emit import reach_claims_tree as rct
from coordinator_core.ops.dispatch_emit.reach_claims import REACH_OWED, ReachClaim, reach_gate
from coordinator_core.ops.dispatch_emit.reach_claims_tree import REACH_CLOSURE_DEPTH, judge_reach_claims
from coordinator_core.win_portability import no_console_creationflags


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, **no_console_creationflags()
    )


def _repo(tmp_path: Path, files: dict[str, str], commit: bool = False) -> Path:
    repo = tmp_path / "repo"
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    repo.mkdir(exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    if commit:
        _git(repo, "commit", "-q", "-m", "base")
    return repo


def _judge(repo: Path, x: str, y: str, **kw):
    (v,) = judge_reach_claims(repo, [ReachClaim(x, y, f"`{x}` reaches `{y}`")], **kw)
    return v


_R40 = {
    "pkg/__init__.py": "",
    "pkg/lib/__init__.py": "",
    "pkg/lib/a.py": "def helper_a(q):\n    return q\n",
    "pkg/lib/hooks.py": "def load_hookimpl(q):\n    return q\n",
    "pkg/tools/__init__.py": "",
    "pkg/tools/trace.py": "from pkg.lib.a import helper_a\n\n\ndef project_trace(q):\n    return helper_a(q)\n",
    "pkg/tools/referencers.py": (
        "from pkg.lib.hooks import load_hookimpl\n\n\ndef project_referencers(q):\n    return load_hookimpl(q)\n"
    ),
}


def test_r40_shape_unreachable_and_wired_twin_reachable(tmp_path):
    repo = _repo(tmp_path, _R40)
    bad = _judge(repo, "project_trace", "load_hookimpl")
    assert bad.verdict == "unreachable", bad.why
    assert _judge(repo, "project_referencers", "load_hookimpl").verdict == "reachable"


def test_wired_twin_through_a_transitive_import(tmp_path):
    files = dict(_R40)
    files["pkg/lib/a.py"] = "from pkg.lib.hooks import load_hookimpl\n\n\ndef helper_a(q):\n    return load_hookimpl(q)\n"
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project_trace", "load_hookimpl").verdict == "reachable"


def _chain(n_hops: int) -> dict[str, str]:
    files = {"c/__init__.py": "", "c/m0.py": "from c import m1\n\n\ndef start_fn():\n    return m1\n"}
    for i in range(1, n_hops):
        files[f"c/m{i}.py"] = f"from c import m{i + 1}\n"
    files[f"c/m{n_hops}.py"] = "def end_fn():\n    return 1\n"
    return files


def test_depth_bound_path_at_the_depth_is_reachable(tmp_path):
    repo = _repo(tmp_path, _chain(REACH_CLOSURE_DEPTH))
    assert _judge(repo, "start_fn", "end_fn").verdict == "reachable"


def test_path_one_hop_deeper_than_the_depth_is_undecidable_never_unreachable(tmp_path):
    repo = _repo(tmp_path, _chain(REACH_CLOSURE_DEPTH + 1))
    v = _judge(repo, "start_fn", "end_fn")
    assert v.verdict == "undecidable", v.why
    assert "deeper" in v.why


def test_undefined_side_is_undecidable(tmp_path):
    repo = _repo(tmp_path, _R40)
    assert _judge(repo, "no_such_tool", "load_hookimpl").verdict == "undecidable"
    assert _judge(repo, "project_trace", "no_such_target").verdict == "undecidable"


def test_symbol_only_in_a_test_file_is_undecidable(tmp_path):
    files = dict(_R40)
    files["pkg/tests/test_x.py"] = "def only_in_tests():\n    return 1\n"
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project_trace", "only_in_tests").verdict == "undecidable"


@pytest.mark.parametrize("marker", ["getattr(m, name)", "importlib.import_module(n)", "__import__(n)"])
def test_dynamic_dispatch_marker_in_the_closure_is_undecidable(tmp_path, marker):
    files = dict(_R40)
    files["pkg/lib/a.py"] = f"def helper_a(q):\n    return {marker}\n"
    repo = _repo(tmp_path, files)
    v = _judge(repo, "project_trace", "load_hookimpl")
    assert v.verdict == "undecidable", v.why
    assert "dynamic" in v.why


def test_unresolved_in_repo_import_is_undecidable(tmp_path):
    files = dict(_R40)
    files["pkg/lib/a.py"] = "from pkg.lib.gone import thing\n\n\ndef helper_a(q):\n    return thing\n"
    repo = _repo(tmp_path, files)
    v = _judge(repo, "project_trace", "load_hookimpl")
    assert v.verdict == "undecidable", v.why
    assert "unresolved" in v.why


def test_external_import_does_not_block_unreachable(tmp_path):
    files = dict(_R40)
    files["pkg/lib/a.py"] = "import os\nfrom collections import OrderedDict\n\n\ndef helper_a(q):\n    return os, OrderedDict\n"
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project_trace", "load_hookimpl").verdict == "unreachable"


def test_relative_imports_resolve(tmp_path):
    files = dict(_R40)
    files["pkg/tools/trace.py"] = "from ..lib.hooks import load_hookimpl\n\n\ndef project_trace(q):\n    return load_hookimpl(q)\n"
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project_trace", "load_hookimpl").verdict == "reachable"
    files["pkg/tools/trace.py"] = "from ..lib.a import helper_a\n\n\ndef project_trace(q):\n    return helper_a(q)\n"
    repo2 = _repo(tmp_path / "two", files)
    assert _judge(repo2, "project_trace", "load_hookimpl").verdict == "unreachable"


def test_string_literal_registration_defines_a_symbol(tmp_path):
    files = dict(_R40)
    files["pkg/tools/trace.py"] = (
        "from pkg.lib.a import helper_a\n\n\n@register_op(\"project.trace\")\ndef _h(q):\n    return helper_a(q)\n"
    )
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project.trace", "load_hookimpl").verdict == "unreachable"


def test_file_symbol_and_file_forms(tmp_path):
    repo = _repo(tmp_path, _R40)
    assert _judge(repo, "pkg/tools/trace.py:project_trace", "load_hookimpl").verdict == "unreachable"
    assert _judge(repo, "pkg/tools/referencers.py:project_referencers", "load_hookimpl").verdict == "reachable"
    assert _judge(repo, "pkg/tools/trace.py", "pkg/lib/a.py").verdict == "reachable"
    assert _judge(repo, "pkg/tools/trace.py", "pkg/lib/hooks.py").verdict == "unreachable"


def test_typescript_relative_imports(tmp_path):
    files = {
        "web/a.ts": "import { wired } from './b';\nexport function startTs() { return wired(); }\n",
        "web/b.ts": "export function wired() { return endTs(); }\nexport function endTs() { return 1; }\n",
        "web/c.ts": "export function island() { return 2; }\n",
    }
    repo = _repo(tmp_path, files)
    assert _judge(repo, "startTs", "endTs").verdict == "reachable"
    assert _judge(repo, "island", "endTs").verdict == "unreachable"


def test_x_defined_only_in_an_unindexed_landing_path(tmp_path):
    files = dict(_R40)
    repo = _repo(tmp_path, files)
    new = repo / "pkg/tools/fresh.py"
    new.write_text("from pkg.lib.hooks import load_hookimpl\n\n\ndef fresh_tool():\n    return load_hookimpl(1)\n", encoding="utf-8")
    assert _judge(repo, "fresh_tool", "load_hookimpl").verdict == "undecidable"
    assert _judge(repo, "fresh_tool", "load_hookimpl", landing_paths=["pkg/tools/fresh.py"]).verdict == "reachable"
    new.write_text("def fresh_tool():\n    return 1\n", encoding="utf-8")
    assert _judge(repo, "fresh_tool", "load_hookimpl", landing_paths=["pkg/tools/fresh.py"]).verdict == "unreachable"


def test_reach_only_through_a_withheld_worktree_edit_is_not_reachable(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    (repo / "pkg/lib/a.py").write_text(
        "from pkg.lib.hooks import load_hookimpl\n\n\ndef helper_a(q):\n    return load_hookimpl(q)\n", encoding="utf-8"
    )
    withheld = _judge(repo, "project_trace", "load_hookimpl", withheld_paths=["pkg/lib/a.py"])
    assert withheld.verdict == "unreachable", withheld.why
    landing = _judge(repo, "project_trace", "load_hookimpl", landing_paths=["pkg/lib/a.py"])
    assert landing.verdict == "reachable"


def test_withheld_file_untracked_at_head_reads_absent(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    (repo / "pkg/tools/fresh.py").write_text("def fresh_tool():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "pkg/tools/fresh.py")
    v = _judge(repo, "fresh_tool", "load_hookimpl", withheld_paths=["pkg/tools/fresh.py"])
    assert v.verdict == "undecidable"


def test_deleted_path_is_never_the_reason_for_reachable(tmp_path):
    files = dict(_R40)
    files["pkg/lib/a.py"] = "from pkg.lib.hooks import load_hookimpl\n\n\ndef helper_a(q):\n    return load_hookimpl(q)\n"
    repo = _repo(tmp_path, files)
    assert _judge(repo, "project_trace", "load_hookimpl").verdict == "reachable"
    v = _judge(repo, "project_trace", "load_hookimpl", deleted_paths=["pkg/lib/a.py"])
    assert v.verdict != "reachable"


def test_no_claims_and_unreadable_index(tmp_path):
    assert judge_reach_claims(tmp_path, []) == ()
    plain = tmp_path / "plain"
    plain.mkdir()
    v = _judge(plain, "a", "b")
    assert v.verdict == "undecidable"


def test_scan_makes_at_most_one_process_spawn(tmp_path, monkeypatch):
    repo = _repo(tmp_path, _R40, commit=True)
    spawns = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k):
            spawns.append(a)
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", _Counting)
    assert _judge(repo, "project_trace", "load_hookimpl", withheld_paths=["pkg/lib/a.py"]).verdict == "unreachable"
    assert len(spawns) == 1


def test_judge_reads_only_landing_withheld_hit_and_closure_files(tmp_path, monkeypatch):
    files = dict(_R40)
    for i in range(30):
        files[f"decoy/d{i}.py"] = f"def decoy_{i}():\n    return {i}\n"
    files["decoy/mentions.py"] = "# load_hookimpl is only mentioned, never defined\nx = 1\n"
    repo = _repo(tmp_path, files, commit=True)
    (repo / "pkg/tools/fresh.py").write_text("def fresh_tool():\n    return 1\n", encoding="utf-8")
    reads: list[str] = []
    real = Path.read_bytes

    def _spy(self):
        reads.append(self.relative_to(repo).as_posix())
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", _spy)
    v = _judge(repo, "fresh_tool", "load_hookimpl", landing_paths=["pkg/tools/fresh.py"])
    assert v.verdict == "unreachable", v.why
    reads = [r for r in reads if not r.startswith(".git/")]
    assert set(reads) <= {"pkg/tools/fresh.py"}, reads


def test_common_name_definitions_come_from_the_grep_not_file_reads(tmp_path, monkeypatch):
    files = dict(_R40)
    for i in range(30):
        files[f"decoy/d{i}.py"] = f"def main():\n    return run({i})\n\n\ndef run(x):\n    return x\n"
    files["decoy/mention.py"] = "# run is called, main is mentioned\nrun(1)\nx = main\n"
    repo = _repo(tmp_path, files, commit=True)
    reads: list[str] = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (reads.append(self.relative_to(repo).as_posix()), real(self))[1])
    (v,) = judge_reach_claims(repo, [ReachClaim("main", "run", "`main` reaches `run`")])
    assert v.verdict == "reachable", v.why
    decoy_reads = sorted({r for r in reads if r.startswith("decoy/")})
    assert decoy_reads == ["decoy/d0.py"], decoy_reads  # d0 sorts first among main's definers: the closure walk starts there


def test_definition_shapes_are_found_by_the_grep_and_non_definitions_are_not(tmp_path):
    files = {
        "a/one.py": "def alpha_fn():\n    return 1\n",
        "a/two.ts": "export const beta_fn = () => 1;\n",
        "a/three.py": "x = alpha_fn()\n# beta_fn mentioned\n",
        "a/four.py": "@register_op(\"gamma.op\")\ndef _h():\n    return 1\n",
    }
    repo = _repo(tmp_path, files, commit=True)
    hits = rct._index_def_hits(repo, ["alpha_fn", "beta_fn", "gamma.op"])
    assert hits == {"a/one.py": {"alpha_fn"}, "a/two.ts": {"beta_fn"}, "a/four.py": {"gamma.op"}}


def test_landing_file_with_a_token_but_no_definition_defines_nothing(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    (repo / "pkg/tools/fresh.py").write_text("x = fresh_tool\n", encoding="utf-8")
    v = _judge(repo, "fresh_tool", "load_hookimpl", landing_paths=["pkg/tools/fresh.py"])
    assert v.verdict == "undecidable"


def test_git_grep_failure_is_undecidable_not_a_crash(tmp_path, monkeypatch):
    repo = _repo(tmp_path, _R40, commit=True)
    monkeypatch.setattr(rct, "_index_def_hits", lambda root, syms: None)
    v = _judge(repo, "project_trace", "load_hookimpl")
    assert v.verdict == "undecidable"
    assert "git grep" in v.why


def _capture_grep(monkeypatch):
    calls: list[tuple[list[str], object]] = []
    real = rct._index_def_hits

    def _spy(root, syms, pathspec=None):
        calls.append((list(syms), pathspec))
        return real(root, syms, pathspec) if pathspec is not None else real(root, syms)

    monkeypatch.setattr(rct, "_index_def_hits", _spy)
    return calls


def _count_popen(monkeypatch):
    spawns: list[object] = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k):
            spawns.append(a)
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", _Counting)
    return spawns


def _big_repo(tmp_path: Path, decoys: int = 12) -> Path:
    files = dict(_R40)
    for i in range(decoys):
        files[f"decoy/d{i}.py"] = f"def decoy_{i}():\n    return {i}\n"
    files["decoy/hooks_twin.py"] = "def load_hookimpl(q):\n    return q\n"
    files["pkg/tools/lonely.py"] = "def lonely_fn(q):\n    return q\n"
    return _repo(tmp_path, files, commit=True)


def test_git_spawn_count_is_independent_of_the_number_of_landing_and_withheld_paths(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    for n in (1, 40):
        landing = []
        for i in range(n):
            rel = f"pkg/tools/new_{n}_{i}.py"
            (repo / rel).write_text(f"def fresh_{n}_{i}():\n    return {i}\n", encoding="utf-8")
            landing.append(rel)
        spawns = _count_popen(monkeypatch)
        v = _judge(repo, "project_trace", "load_hookimpl", landing_paths=landing, withheld_paths=["pkg/lib/a.py"])
        assert v.verdict == "unreachable", v.why
        assert len(spawns) == 1, (n, len(spawns))
        monkeypatch.undo()


def test_qualified_symbols_grep_only_their_files_and_keep_the_verdict(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    calls = _capture_grep(monkeypatch)
    v = _judge(repo, "pkg/tools/trace.py:project_trace", "pkg/lib/a.py:helper_a")
    assert v.verdict == "reachable", v.why
    (_, pathspec), = calls
    assert pathspec == ["pkg/lib/a.py", "pkg/tools/trace.py"]


def test_unqualified_symbols_under_the_cap_grep_the_whole_index(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    calls = _capture_grep(monkeypatch)
    assert _judge(repo, "project_trace", "load_hookimpl").verdict == "unreachable"
    (_, pathspec), = calls
    assert pathspec is None


def test_past_the_cap_the_grep_is_scoped_to_the_claims_directories_and_never_proves_unreachable(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    calls = _capture_grep(monkeypatch)
    spawns = _count_popen(monkeypatch)
    assert _judge(repo, "project_trace", "lonely_fn").verdict == "unreachable"  # whole index: still provable
    calls.clear()
    spawns.clear()
    monkeypatch.setattr(rct, "INDEX_SCAN_FILE_CAP", 5)
    v = _judge(repo, "project_trace", "lonely_fn", landing_paths=["pkg/tools/trace.py"])
    assert v.verdict == "undecidable" and "scoped" in v.why
    assert len(spawns) == 1
    (_, pathspec), = calls
    assert pathspec and all(p.startswith("pkg/tools/") for p in pathspec), pathspec
    assert not any(p.startswith("decoy/") or p.startswith("*") for p in pathspec)


def test_past_the_cap_a_reachable_claim_inside_the_scope_stays_reachable(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    monkeypatch.setattr(rct, "INDEX_SCAN_FILE_CAP", 5)
    v = _judge(repo, "project_trace", "helper_a", landing_paths=["pkg/tools/trace.py", "pkg/lib/a.py"])
    assert v.verdict == "reachable", v.why


def test_claim_reachable_from_landing_definers_spawns_no_git(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    (repo / "pkg/tools/fresh.py").write_text("from pkg.lib.a import helper_a\n\n\ndef fresh_tool():\n    return helper_a(1)\n", encoding="utf-8")
    (repo / "pkg/lib/a.py").write_text("def helper_a(q):\n    return q\n", encoding="utf-8")
    calls = _capture_grep(monkeypatch)
    spawns = _count_popen(monkeypatch)
    v = _judge(repo, "fresh_tool", "helper_a", landing_paths=["pkg/tools/fresh.py", "pkg/lib/a.py"])
    assert v.verdict == "reachable", v.why
    assert calls == [] and spawns == []


def _replayed_landing_repo(tmp_path: Path) -> Path:
    files = dict(_R40)
    for i in range(12):
        files[f"decoy/d{i}.py"] = f"def decoy_{i}():\n    return {i}\n"
    repo = _repo(tmp_path, files, commit=True)
    (repo / "pkg/tools/adopt.py").write_text(
        "def _handler(q):\n    return adopt(q)\n\n\ndef adopt(q):\n    return _credit(q) + _record(q)\n\n\n"
        "def _credit(q):\n    return q\n\n\ndef _record(q):\n    return q\n",
        encoding="utf-8",
    )
    (repo / "pkg/lib/a.py").write_text("def helper_a(q):\n    return q + 1\n", encoding="utf-8")
    return repo


def _replayed_claims() -> list[ReachClaim]:
    return [ReachClaim(x, y, f"`{x}` reaches `{y}`") for x, y in (("_handler", "adopt"), ("adopt", "_credit"), ("adopt", "_record"))]


def test_landing_resolved_claims_never_read_the_index_and_spawn_nothing(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    repo = _replayed_landing_repo(tmp_path)
    reads: list[str] = []

    def _boom(root):
        reads.append("index")
        raise AssertionError("the index must not be read when the landing definers decide every claim")

    monkeypatch.setattr(git_state, "read_index_paths", _boom)
    monkeypatch.setattr(git_state, "read_index", _boom)
    spawns = _count_popen(monkeypatch)
    out = judge_reach_claims(
        repo, _replayed_claims(), landing_paths=["pkg/tools/adopt.py"], withheld_paths=["pkg/lib/a.py"]
    )
    assert [v.verdict for v in out] == ["reachable"] * 3, [v.why for v in out]
    assert reads == [] and spawns == []


def test_withheld_plus_landing_that_needs_the_grep_spawns_once_and_reads_the_index_once(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    repo = _replayed_landing_repo(tmp_path)
    reads: list[str] = []
    real = git_state.read_index_paths
    monkeypatch.setattr(git_state, "read_index_paths", lambda root: (reads.append("index"), real(root))[1])
    spawns = _count_popen(monkeypatch)
    claims = _replayed_claims() + [ReachClaim("project_trace", "load_hookimpl", "`project_trace` reaches `load_hookimpl`")]
    out = judge_reach_claims(repo, claims, landing_paths=["pkg/tools/adopt.py"], withheld_paths=["pkg/lib/a.py"])
    assert [v.verdict for v in out] == ["reachable"] * 3 + ["unreachable"], [v.why for v in out]
    assert len(spawns) == 1 and len(reads) == 1


def test_unreadable_index_is_undecidable_when_the_claims_need_it(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    repo = _replayed_landing_repo(tmp_path)

    def _bad(root):
        raise OSError("boom")

    monkeypatch.setattr(git_state, "read_index_paths", _bad)
    v = _judge(repo, "project_trace", "load_hookimpl")
    assert v.verdict == "undecidable" and "index unreadable" in v.why


def test_past_the_cap_with_nothing_to_scope_runs_no_grep(tmp_path, monkeypatch):
    repo = _big_repo(tmp_path)
    monkeypatch.setattr(rct, "INDEX_SCAN_FILE_CAP", 5)
    calls = _capture_grep(monkeypatch)
    spawns = _count_popen(monkeypatch)
    v = _judge(repo, "project_trace", "load_hookimpl")
    assert v.verdict == "undecidable"
    assert calls == [] and spawns == []


_NOTE = "`project_trace` reaches `load_hookimpl`"


def _raise_deadline(monkeypatch, **kw):
    def boom(*a, **k):
        raise land_deadline.LandDeadlineExceeded(**kw)

    monkeypatch.setattr(rct, "judge_reach_claims", boom)


@pytest.mark.parametrize("bound", [land_deadline.BOUND_STEP, land_deadline.BOUND_BUDGET])
def test_gate_records_an_overrun_judge_step_as_owed(tmp_path, monkeypatch, bound):
    _raise_deadline(monkeypatch, leg=rct.GREP_STEP, step=True, bound_by=bound)
    refusal, reply = reach_gate(tmp_path, _NOTE)
    assert refusal is None
    assert reply[REACH_OWED] == [rct.GREP_STEP]
    assert reply["checked"] == 1 and reply["unreachable"] == [] and len(reply["undecidable"]) == 1


@pytest.mark.parametrize(
    "kw",
    [
        {"leg": "other_leg", "step": True, "bound_by": land_deadline.BOUND_STEP},
        {"leg": rct.GREP_STEP, "step": False, "bound_by": land_deadline.BOUND_STEP},
        {"leg": rct.GREP_STEP, "step": True, "bound_by": land_deadline.BOUND_DISPATCHER},
        {"leg": rct.GREP_STEP, "step": True, "bound_by": land_deadline.BOUND_SERVER_WINDOW},
        {"leg": rct.GREP_STEP, "step": True, "bound_by": land_deadline.BOUND_WALL_CEILING},
    ],
)
def test_gate_reraises_any_other_breach(tmp_path, monkeypatch, kw):
    _raise_deadline(monkeypatch, **kw)
    with pytest.raises(land_deadline.LandDeadlineExceeded):
        reach_gate(tmp_path, _NOTE)


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _slow_reads(monkeypatch, clock: _Clock, per_read: float):
    monkeypatch.setattr(land_deadline, "_now", clock)
    real = rct._Tree.bytes

    def slow(self, rel):
        clock.t += per_read
        return real(self, rel)

    monkeypatch.setattr(rct._Tree, "bytes", slow)


def _landing_repo(tmp_path):
    return _repo(
        tmp_path,
        {"pkg/a.py": "def src_fn():\n    return 1\n", "pkg/b.py": "def dst_fn():\n    return 2\n"},
    )


def test_slow_landing_scans_breach_the_judge_share_and_the_gate_records_owed(tmp_path, monkeypatch):
    repo = _landing_repo(tmp_path)
    clock = _Clock()
    _slow_reads(monkeypatch, clock, per_read=1.5)
    with land_deadline.scope(10.0):
        refusal, reply = reach_gate(
            repo, "`src_fn` reaches `dst_fn`", landing_paths=["pkg/a.py", "pkg/b.py"]
        )
        assert refusal is None
        assert reply[REACH_OWED] == [rct.GREP_STEP]
        from coordinator_core.ops.dispatch_emit.clean_overlay_verify import REVERIFY_STEP_SECS

        with land_deadline.step("later", REVERIFY_STEP_SECS) as secs:
            assert secs > 0


def test_a_judge_inside_its_share_is_untouched_by_the_outer_step(tmp_path, monkeypatch):
    repo = _landing_repo(tmp_path)
    clock = _Clock()
    _slow_reads(monkeypatch, clock, per_read=0.1)
    with land_deadline.scope(10.0):
        refusal, reply = reach_gate(
            repo, "`src_fn` reaches `dst_fn`", landing_paths=["pkg/a.py", "pkg/b.py"]
        )
    assert not reply.get(REACH_OWED)


def test_the_judge_share_keeps_a_floor_after_the_pre_judge_legs_and_is_zero_with_no_room(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(land_deadline, "_now", clock)
    assert rct.GREP_STEP in land_deadline.OWED_STEPS
    with land_deadline.scope(10.0):
        assert rct._judge_share_secs() == rct.JUDGE_SHARE_SECS
        assert rct.JUDGE_SHARE_SECS + land_deadline.REVERIFY_RESERVE_SECS <= (
            land_deadline.LAND_BUDGET_SECS + land_deadline.RESERVE_SECS
        )
        clock.t += 2.0
        assert rct._judge_share_secs() >= 1.0
        clock.t += 10.0 + 3.0 - 2.0 - land_deadline.REVERIFY_RESERVE_SECS - 0.5
        assert rct._judge_share_secs() == pytest.approx(0.5)
        clock.t += 1.0
        assert rct._judge_share_secs() == 0.0


def test_a_judge_that_runs_past_its_bound_between_polls_is_recorded_owed(tmp_path, monkeypatch):
    repo = _landing_repo(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(land_deadline, "_now", clock)
    real = rct._judge_tree

    def slow(*a, **k):
        out = real(*a, **k)
        clock.t += 3.0
        return out

    monkeypatch.setattr(rct, "_judge_tree", slow)
    with land_deadline.scope(10.0):
        clock.t += 2.0
        refusal, reply = reach_gate(
            repo, "`src_fn` reaches `dst_fn`", landing_paths=["pkg/a.py", "pkg/b.py"]
        )
        assert refusal is None
        assert reply[REACH_OWED] == [rct.GREP_STEP]


def test_an_unscoped_judge_opens_no_outer_step(tmp_path, monkeypatch):
    repo = _landing_repo(tmp_path)
    opened: list = []
    real = land_deadline.step
    monkeypatch.setattr(land_deadline, "step", lambda *a, **k: (opened.append(a), real(*a, **k))[1])
    judge_reach_claims(repo, [ReachClaim("src_fn", "dst_fn", "n")], landing_paths=["pkg/a.py", "pkg/b.py"])
    assert land_deadline.leg_costs() == []
    assert all(a[1] == rct.GREP_STEP_SECS for a in opened)


def test_premise_sidecar_target_claims_are_advisory_never_refused(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    sidecar = repo / ".coordinator-local/workflow-sidecars/r1/probe-ok.txt"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("probe ok\n", encoding="utf-8")
    for target in (
        ".coordinator-local/workflow-sidecars/r1/probe-ok.txt",
        "probe-ok.txt",
        "scratch/run1/probe-ok.txt",
        "/tmp/probe-ok.txt",
    ):
        v = _judge(repo, "Write", target)
        assert v.verdict == "advisory", (target, v.why)


def test_sidecar_claim_through_the_gate_lands_and_is_reported_advisory(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    (repo / "probe-ok.txt").write_text("probe ok\n", encoding="utf-8")  # untracked probe artifact
    note = "the X1 worker's `Write` reaches `probe-ok.txt`\n"
    refusal, reply = reach_gate(repo, note)
    assert refusal is None
    assert reply["advisory"] and not reply["unreachable"] and not reply["undecidable"]


def test_a_tracked_tree_file_target_the_closure_cannot_reach_still_refuses(tmp_path):
    files = dict(_R40)
    files["coordinator_core/real_file.py"] = "def real_fn():\n    return 1\n"
    repo = _repo(tmp_path, files, commit=True)
    v = _judge(repo, "project_trace", "coordinator_core/real_file.py")
    assert v.verdict == "unreachable", v.why
    refusal, reply = reach_gate(repo, "`project_trace` reaches `coordinator_core/real_file.py`\n")
    assert refusal is not None and refusal.startswith("reach-claim-unreachable")
    assert reply["unreachable"] and not reply.get("advisory")


def test_advisory_and_judged_claims_each_keep_their_verdict_in_claim_order(tmp_path):
    repo = _repo(tmp_path, _R40, commit=True)
    claims = (
        ReachClaim("Write", "probe-ok.txt", "a1"),
        ReachClaim("project_referencers", "load_hookimpl", "a2"),
    )
    vs = judge_reach_claims(repo, claims)
    assert [(v.claim.anchor, v.verdict) for v in vs] == [("a1", "advisory"), ("a2", "reachable")]


_PROD_TABLE = [
    ("pkg/mod.py", True),
    ("pkg/contest.py", True),
    ("pkg/tests/a.py", False),
    ("pkg/test_a.py", False),
    ("pkg/a_test.py", False),
    ("web/a.test.ts", False),
    ("web/a.spec.js", False),
    ("web/__tests__/a.ts", False),
    ("web/node_modules/x/a.js", False),
    ("pkg/fixtures/a.py", False),
    ("pkg/fixture/a.py", False),
    ("pkg/latest.py", True),
    ("pkg/readme.md", False),
    ("src/lib.rs", True),
]


@pytest.mark.parametrize("path,expected", _PROD_TABLE)
def test_prod_hint_fast_path_agrees_with_the_test_regex(path, expected):
    assert rct._prod(path) is expected
    assert rct._prod(path) == (path.endswith(rct._CODE_EXT) and not rct._TEST_RE.search(path))


def test_the_index_read_keeps_only_code_extensions_and_membership_is_unchanged(tmp_path):
    repo = _repo(
        tmp_path,
        {"pkg/a.py": "x = 1\n", "pkg/b.py": "y = 2\n", "pkg/notes.md": "n\n", "pkg/tests/t.py": "z = 3\n"},
        commit=True,
    )
    files = rct._TreeFiles(repo, set(), set(), set(), None)
    assert files.indexed() == frozenset({"pkg/a.py", "pkg/b.py", "pkg/tests/t.py"})
    assert "pkg/a.py" in files and "pkg/notes.md" not in files and "pkg/tests/t.py" not in files
    assert files.all() == {"pkg/a.py", "pkg/b.py"}
