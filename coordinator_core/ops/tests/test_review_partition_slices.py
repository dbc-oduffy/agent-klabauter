"""review.partition_slices: grouping rule, gate verdict gating, in-process freeze, registry."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.review_partition_slices import MAX_SLICES, group_paths, partition_slices
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    (tmp_path / "seed.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "seed.py")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def _write(repo: Path, rels: list[str], lines: int) -> None:
    for rel in rels:
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("v = 1\n" * lines, encoding="utf-8")


def test_group_paths_merges_to_at_most_six_deterministically():
    paths = [f"d{i}/s{i}/f{j}.py" for i in range(9) for j in range(2)] + ["top.py"]
    groups = group_paths(paths)
    assert 1 <= len(groups) <= MAX_SLICES
    assert sorted(p for g in groups for p in g) == sorted(paths)
    assert groups == group_paths(list(reversed(paths)))


def test_group_paths_keys_on_first_two_directory_segments():
    groups = group_paths(["a/b/c/x.py", "a/b/y.py", "a/z.py", "top.py"])
    assert ["a/b/c/x.py", "a/b/y.py"] in groups
    assert ["a/z.py"] in groups and ["top.py"] in groups


def test_nineteen_file_multi_directory_diff_partitions_into_frozen_slices(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    started = time.process_time()
    result = partition_slices(repo, base, rels, "run-prep")
    cpu_s = time.process_time() - started
    assert result["error"] is None
    assert result["verdict"] == "PARTITION-MANDATORY"
    assert 1 <= len(result["slices"]) <= MAX_SLICES
    assert sorted(p for s in result["slices"] for p in s["paths"]) == sorted(rels)
    for s in result["slices"]:
        assert s["slice_id"].startswith("run-prep-")
        assert Path(s["diff_path"]).read_text(encoding="utf-8").startswith("diff --git")
    assert cpu_s < 0.5


def test_small_diff_is_single_reviewer_ok_with_no_partition(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, ["a/b/one.py", "c/d/two.py"], 3)
    result = partition_slices(repo, base, ["a/b/one.py", "c/d/two.py"], "run-prep")
    assert result["error"] is None
    assert result["verdict"] == "single-reviewer-ok"
    assert result["slices"] == []
    assert sorted(result["product_paths"]) == ["a/b/one.py", "c/d/two.py"]


def test_missing_inputs_are_a_structured_error(repo):
    assert partition_slices(repo, "", ["a.py"], "p")["error"]


def _peer_tree(repo: Path):
    """Commit base..terminal over declared paths, then leave a peer's uncommitted edit and an
    untracked file under a declared directory in the shared tree."""
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "work")
    terminal = _git(repo, "rev-parse", "HEAD").strip()
    (repo / rels[0]).write_text("v = 1\n" * 30 + "peer_edit = 1\n", encoding="utf-8")
    (repo / "pkg0" / "sub0").mkdir(parents=True, exist_ok=True)
    (repo / "pkg0" / "sub0" / "peer_untracked.py").write_text("p = 1\n" * 40, encoding="utf-8")
    declared = rels + ["pkg0/sub0"]
    return base, terminal, rels, declared


def test_range_mode_omits_a_peers_uncommitted_and_untracked_files(repo):
    base, terminal, rels, declared = _peer_tree(repo)
    result = partition_slices(repo, base, declared, "rng", head=terminal)
    assert result["error"] is None
    assert result["verdict"] == "PARTITION-MANDATORY"
    assert "pkg0/sub0/peer_untracked.py" not in result["product_paths"]
    assert sorted(result["product_paths"]) == sorted(rels)
    assert result["slices"]
    for s in result["slices"]:
        text = Path(s["diff_path"]).read_text(encoding="utf-8")
        assert "peer_untracked" not in text
        assert "peer_edit" not in text
        assert set(s["paths"]) <= set(rels)


def test_worktree_mode_still_reports_the_peers_files(repo):
    base, _terminal, rels, declared = _peer_tree(repo)
    result = partition_slices(repo, base, declared, "wt")
    assert result["error"] is None
    assert "pkg0/sub0/peer_untracked.py" in result["product_paths"]


def test_handler_requires_exactly_one_of_head_and_worktree(repo):
    from coordinator_core.ops.review_partition_slices import _handler  # noqa: PLC0415

    base = _git(repo, "rev-parse", "HEAD").strip()
    common = {"base": base, "paths": ["seed.py"], "slice_prefix": "p"}
    both = _handler({**common, "head": base, "worktree": True}, repo)
    neither = _handler(dict(common), repo)
    assert both.get("error") and neither.get("error")
    assert "exactly one" in both["error"] and "exactly one" in neither["error"]


def test_range_mode_numstat_failure_is_returned_as_error_not_raised(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    result = partition_slices(repo, base, ["seed.py"], "bad", head="no-such-ref-xyz")
    assert result["error"]
    assert "numstat" in result["error"]
    assert result["slices"] == [] and result["verdict"] is None


def test_range_mode_freezes_each_partition_slice_with_only_its_own_paths(repo):
    base, terminal, rels, _declared = _peer_tree(repo)
    result = partition_slices(repo, base, rels, "own", head=terminal)
    assert result["error"] is None and len(result["slices"]) > 1
    for s in result["slices"]:
        text = Path(s["diff_path"]).read_text(encoding="utf-8")
        for other in rels:
            assert (f"b/{other}" in text) == (other in s["paths"])


def _peer_then_own(repo: Path):
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    _write(repo, ["pkg0/sub0/shared.py"], 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "peer work")
    peer = _git(repo, "rev-parse", "HEAD").strip()
    shared = repo / "pkg0" / "sub0" / "shared.py"
    shared.write_text("v = 1\n" * 40 + "own_line = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "own work")
    terminal = _git(repo, "rev-parse", "HEAD").strip()
    return base, peer, terminal, rels + ["pkg0/sub0/shared.py"]


def test_path_bases_excludes_peer_hunks_and_keeps_own(repo):
    base, peer, terminal, declared = _peer_then_own(repo)
    plain = partition_slices(repo, base, declared, "pb0", head=terminal)
    mapped = partition_slices(
        repo, base, declared, "pb1", head=terminal, path_bases={"pkg0/sub0/shared.py": peer}
    )
    assert plain["error"] is None and mapped["error"] is None
    assert mapped["loc"] == plain["loc"] - 40
    shared_diffs = [
        Path(s["diff_path"]).read_text(encoding="utf-8")
        for s in mapped["slices"]
        if "pkg0/sub0/shared.py" in s["paths"]
    ]
    assert len(shared_diffs) == 1
    assert "own_line" in shared_diffs[0] and "+v = 1" not in shared_diffs[0]
    assert sorted(p for s in mapped["slices"] for p in s["paths"]) == sorted(declared)


def test_empty_path_bases_matches_none_byte_for_byte(repo):
    base, _peer, terminal, declared = _peer_then_own(repo)
    a = partition_slices(repo, base, declared, "nb-a", head=terminal)
    b = partition_slices(repo, base, declared, "nb-b", head=terminal, path_bases={})
    assert (a["loc"], a["product_paths"], [s["paths"] for s in a["slices"]]) == (
        b["loc"], b["product_paths"], [s["paths"] for s in b["slices"]]
    )
    for sa, sb in zip(a["slices"], b["slices"]):
        assert Path(sa["diff_path"]).read_bytes() == Path(sb["diff_path"]).read_bytes()


def test_head_fallback_freezes_withheld_tracked_edit_and_untracked_file(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "seed.py").write_text("x = 1\n" + "y = 2\n" * 5, encoding="utf-8")
    _write(repo, ["new/dir/fresh.py"], 5)
    result = partition_slices(
        repo, base, ["seed.py", "new/dir/fresh.py"], "fb", head=base,
        head_fallback=["seed.py", "new/dir/fresh.py"],
    )
    assert result["error"] is None
    assert result["fallback_paths"] == ["new/dir/fresh.py", "seed.py"]
    assert sorted(p for s in result["slices"] for p in s["paths"]) == ["new/dir/fresh.py", "seed.py"]
    for s in result["slices"]:
        assert Path(s["diff_path"]).read_text(encoding="utf-8").startswith("diff --git")


def test_head_fallback_skips_paths_with_a_range_delta_and_empty_is_unchanged(repo):
    base, _peer, terminal, declared = _peer_then_own(repo)
    plain = partition_slices(repo, base, declared, "fa", head=terminal)
    fb = partition_slices(repo, base, declared, "fb2", head=terminal, head_fallback=declared)
    assert fb["fallback_paths"] == [] and plain["fallback_paths"] == []
    assert [s["paths"] for s in fb["slices"]] == [s["paths"] for s in plain["slices"]]
    assert fb["loc"] == plain["loc"]


def test_ranged_own_path_with_uncommitted_bytes_freezes_base_to_worktree(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "checkpoint")
    head = _git(repo, "rev-parse", "HEAD").strip()
    dirty = rels[0]
    with (repo / dirty).open("a", encoding="utf-8") as fh:
        fh.write("uncommitted_hunk = 1\n")
    result = partition_slices(repo, base, rels, "wt", head=head, head_fallback=rels)
    assert result["error"] is None
    assert result["worktree_paths"] == [dirty]
    diffs = {p: Path(s["diff_path"]).read_text(encoding="utf-8") for s in result["slices"] for p in s["paths"]}
    assert "+uncommitted_hunk = 1" in diffs[dirty]
    clean = partition_slices(repo, base, rels[1:], "wt2", head=head, head_fallback=rels[1:])
    assert clean["worktree_paths"] == []
    assert all("uncommitted_hunk" not in Path(s["diff_path"]).read_text(encoding="utf-8") for s in clean["slices"])


def test_head_fallback_path_without_delta_yields_no_slice(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    result = partition_slices(repo, base, ["seed.py"], "nd", head=base, head_fallback=["seed.py"])
    assert result["error"] is None and result["slices"] == [] and result["fallback_paths"] == []


_STAGE = {
    "agents": [{
        "agentType": "coordinator:code-reviewer",
        "merge": {"rule": "shared-paths", "min_shared_pct": 50, "result": "one-reviewer-multi-slice"},
    }],
    "lens_fold": {
        "when_rostered": "coordinator:overengineering-reviewer", "fold": "coordinator:code-reviewer",
        "as": "lens-section", "verdict": "per-lens",
    },
}


def _roster_repo(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = ["a/b/x.py", "a/c/y.py", "q/r/z.py", "top.py"]
    _write(repo, rels, 1000)
    return base, rels


def test_roster_merge_groups_slices_sharing_paths_and_lens_fold_follows_rostered(repo):
    base, rels = _roster_repo(repo)
    plain = partition_slices(repo, base, rels, "rm")
    assert "reviewer_groups" not in plain and "lens_folds" not in plain
    result = partition_slices(
        repo, base, rels, "rm", roster=_STAGE, rostered=["coordinator:overengineering-reviewer"],
    )
    assert result["error"] is None and result["slices"] == plain["slices"]
    ids = {p: s["slice_id"] for s in result["slices"] for p in s["paths"]}
    groups = [sorted(g) for g in result["reviewer_groups"]]
    assert sorted([ids["a/b/x.py"], ids["a/c/y.py"]]) in groups
    assert [ids["q/r/z.py"]] in groups and [ids["top.py"]] in groups
    assert result["lens_folds"] == [{
        "folded": "coordinator:overengineering-reviewer", "into": "coordinator:code-reviewer",
        "as": "lens-section", "verdict": "per-lens",
    }]


def test_roster_lens_fold_absent_when_reviewer_not_rostered_and_high_threshold_keeps_slices_apart(repo):
    base, rels = _roster_repo(repo)
    stage = {**_STAGE, "agents": [{"merge": {"rule": "shared-paths", "min_shared_pct": 100}}]}
    result = partition_slices(repo, base, rels, "rn", roster=stage, rostered=[])
    assert "lens_folds" not in result
    assert all(len(g) == 1 for g in result["reviewer_groups"])


def test_op_is_registered_with_a_handler_and_complete_registration():
    from coordinator_core.ipc import get_op_handler  # noqa: PLC0415
    import coordinator_core.ops  # noqa: F401, PLC0415
    from coordinator_core.ops._registry_map import OP_MODULE_MAP  # noqa: PLC0415

    assert get_op_handler("review.partition_slices") is not None
    assert OP_MODULE_MAP["review.partition_slices"] == "coordinator_core.ops.review_partition_slices"


def test_dirty_in_process_names_the_modified_path_and_not_the_clean_one(repo):
    from coordinator_core.ops.review_partition_slices import _dirty_in_process

    _write(repo, ["a.py", "b.py"], 3)
    _git(repo, "add", "a.py", "b.py")
    _git(repo, "commit", "-q", "-m", "ab")
    assert _dirty_in_process(repo, ["a.py", "b.py"]) == set()
    (repo / "b.py").write_text("changed = 1\n", encoding="utf-8")
    assert _dirty_in_process(repo, ["a.py", "b.py"]) == {"b.py"}
    assert _dirty_in_process(repo, ["a.py", "b.py"]) == set(_git(repo, "diff", "--name-only", "HEAD").split())


def test_untracked_in_process_matches_ls_files_others_and_defers_a_directory(repo):
    from coordinator_core.ops.review_partition_slices import _untracked_in_process

    _write(repo, ["t.py", "new.py", "skip.log"], 2)
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(repo, "add", "t.py", ".gitignore")
    _git(repo, "commit", "-q", "-m", "t")
    paths = ["t.py", "new.py", "skip.log"]
    others = set(_git(repo, "ls-files", "--others", "--exclude-standard", "--", *paths).split())
    assert others == {"new.py"}
    assert _untracked_in_process(repo, paths) == others
    (repo / "sub").mkdir()
    assert _untracked_in_process(repo, ["sub"]) is None
    assert _untracked_in_process(repo, ["sub/"]) is None


def test_worktree_measure_in_process_split_agrees_with_the_gate_and_spawns_one_git(repo, monkeypatch):
    from coordinator_core.ops import review_partition_slices as ps
    from coordinator_core.ops.review_brightline_gate import worktree_measure

    _write(repo, ["m.py"], 2)
    _git(repo, "add", "m.py")
    _git(repo, "commit", "-q", "-m", "m")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, ["m.py", "u.py"], 5)
    paths = ["m.py", "u.py"]
    seen: list = []
    real = ps._run_git
    monkeypatch.setattr(ps, "_run_git", lambda argv, cwd: (seen.append(argv), real(argv, cwd))[1])
    assert ps._worktree_measure(base, paths, repo) == worktree_measure(base, paths, str(repo))
    assert [a[0] for a in seen] == ["diff"]


def _mixed_worktree(repo):
    """Modified, deleted, untracked, binary-modified and renamed paths against a committed base."""
    _write(repo, ["mod.py", "del.py", "ren.py"], 6)
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02" * 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "m")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, ["mod.py", "new.py"], 9)
    (repo / "del.py").unlink()
    (repo / "bin.dat").write_bytes(b"\x00\x09" * 90)
    (repo / "ren2.py").write_bytes((repo / "ren.py").read_bytes())
    (repo / "ren.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "reset", "-q", "new.py")
    return base, ["mod.py", "del.py", "bin.dat", "ren.py", "ren2.py", "new.py"]


def test_measure_sections_agrees_with_the_gate_on_the_frozen_worktree_diff(repo):
    from coordinator_core.ops import review_partition_slices as ps
    from coordinator_core.ops.review_brightline_gate import worktree_measure
    from coordinator_core.ops.review_freeze_diff import freeze_diff

    base, paths = _mixed_worktree(repo)
    frozen = freeze_diff(repo, base, "m-prep", paths, worktree=True)
    assert frozen["error"] is None
    sections = ps._diff_sections(Path(frozen["diff_path"]).read_bytes().decode("utf-8"))
    assert ps._measure_sections(sections) == worktree_measure(base, paths, str(repo))


def test_worktree_partition_from_a_whole_diff_runs_no_numstat_and_keeps_each_slice(repo, monkeypatch):
    from coordinator_core.ops import review_partition_slices as ps
    from coordinator_core.ops.review_freeze_diff import freeze_diff

    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    plain = partition_slices(repo, base, rels, "plain")
    seen: list = []
    real = ps._run_git
    monkeypatch.setattr(ps, "_run_git", lambda argv, cwd: (seen.append(argv), real(argv, cwd))[1])
    via_whole = partition_slices(
        repo, base, rels, "whole",
        whole_diff=lambda _out: freeze_diff(repo, base, "whole-g", rels, worktree=True),
    )
    assert via_whole["error"] is None and not seen
    for key in ("verdict", "loc", "surfaces", "product_paths"):
        assert via_whole[key] == plain[key]
    assert [s["paths"] for s in via_whole["slices"]] == [s["paths"] for s in plain["slices"]]

    def texts(s: dict) -> list:
        return sorted(t for _c, t in ps._diff_sections(Path(s["diff_path"]).read_text(encoding="utf-8")))

    for a, b in zip(via_whole["slices"], plain["slices"]):
        assert texts(a) == texts(b)


def test_worktree_partition_whole_diff_refusal_falls_back_to_the_numstat_measure(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, ["a/b/x.py"], 40)
    plain = partition_slices(repo, base, ["a/b/x.py"], "r")
    refused = partition_slices(repo, base, ["a/b/x.py"], "r2", whole_diff=lambda _o: {"error": "boom"})
    assert refused["loc"] == plain["loc"] == 40


def test_untracked_paths_are_attributed_adopted_or_run_added_not_bare_additions(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    rels = [f"pkg{i % 8}/sub{i % 3}/mod{i}.py" for i in range(19)]
    _write(repo, rels, 30)
    out = partition_slices(repo, base, rels, "attr", adopted=[rels[0]])
    assert out["error"] is None and out["slices"]
    assert out["attribution"][rels[0]] == {"untracked": True, "basis": "adopted-draft"}
    assert out["attribution"][rels[1]] == {"untracked": True, "basis": "run-added"}
    carried = {p: a for s in out["slices"] for p, a in s.get("attribution", {}).items()}
    assert carried == out["attribution"]


def test_a_tracked_path_carries_no_attribution(repo):
    _write(repo, ["t.py"], 3)
    _git(repo, "add", "t.py")
    _git(repo, "commit", "-q", "-m", "t")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, ["t.py"], 5)
    out = partition_slices(repo, base, ["t.py"], "tr", adopted=["t.py"])
    assert "attribution" not in out
