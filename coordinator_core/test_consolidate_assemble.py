from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from coordinator_core import consolidate_assemble
from coordinator_core.consolidate_assemble import apply as consolidate_apply
import pytest


def _git(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return lambda args, cwd: SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _refs(*shorts, email: str = "me@x", operator: str = "") -> str:
    lines = []
    for short in shorts:
        refname = f"refs/remotes/{short}" if short.startswith("origin/") else f"refs/heads/{short}"
        lines.append(f"{refname}\t{short}\t{email}\t{operator}\n")
    return "".join(lines)


def _show_stdout(shas) -> str:
    blocks = [
        f"commit {sha}0000\nAuthor: me <me@x>\n\n    subject for {sha}\n\n f | 1 +\n" for sha in shas
    ]
    return "\n".join(blocks)


def _batched_unique(args, commits_for, input=None):
    """Fake the batched union `git log` / tip `rev-parse`; None when `args` is neither.

    `commits_for(ref)` -> that ref's `<sha> <subject>` lines, newest first, as a linear chain.
    """
    sep = "\x1f"
    if args[:2] == ["log", "--no-walk=unsorted"] and "--stdin" in args:
        return SimpleNamespace(returncode=0, stdout=_show_stdout((input or "").split()), stderr="")
    if args[0] == "log" and len(args) > 1 and args[1].startswith("--format="):
        rows: dict[str, str] = {}
        for ref in (a for a in args[2:] if not a.startswith("^")):
            chain = commits_for(ref)
            for i, line in enumerate(chain):
                parent = chain[i + 1].split(" ", 1)[0] if i + 1 < len(chain) else ""
                rows[line.split(" ", 1)[0]] = f"{line.split(' ', 1)[0]}{sep}{parent}{sep}{line}"
        out = "".join(r + "\n" for r in rows.values())
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    if args[0] == "rev-parse" and len(args) > 1 and args[1].endswith("^{commit}"):
        tips = []
        for spec in args[1:]:
            chain = commits_for(spec[: -len("^{commit}")])
            tips.append(chain[0].split(" ", 1)[0] if chain else f"tip-{spec}")
        return SimpleNamespace(returncode=0, stdout="\n".join(tips) + "\n", stderr="")
    return None


def _dispatch(rules, unique=()):

    def _run(args, cwd, input=None):
        batched = _batched_unique(args, lambda ref: list(unique), input)
        if batched is not None:
            return batched
        for prefix, result in rules.items():
            if args[: len(prefix)] == list(prefix):
                return result
        raise AssertionError(f"unexpected git call: {args}")

    return _run


class TestCategorizeBranch:
    def test_current_branch(self) -> None:
        assert consolidate_assemble.categorize_branch("a", "a", "main", "x@y", "x@y") == "current"

    def test_main_branch(self) -> None:
        assert consolidate_assemble.categorize_branch("main", "cur", "main", "x@y", "x@y") == "main"

    def test_mine_stale_when_owned(self) -> None:
        assert (
            consolidate_assemble.categorize_branch("b", "cur", "main", "me@x", "me@x") == "mine-stale"
        )

    def test_others_when_not_owned(self) -> None:
        assert (
            consolidate_assemble.categorize_branch("b", "cur", "main", "other@x", "me@x") == "others"
        )

    def test_cloud_session_when_tip_is_claude_noreply(self) -> None:
        assert (
            consolidate_assemble.categorize_branch("claude/x", "cur", "main", "noreply@anthropic.com", "me@x")
            == "cloud-session"
        )


class TestListBranches:
    def test_parses_local_and_remote_skips_head_alias(self) -> None:
        run_git = _git(
            stdout=_refs("work/a", "main", "origin/main", "origin/stale-remote")
            + "refs/remotes/origin/HEAD\torigin\t\n"
        )
        out = consolidate_assemble.list_branches(run_git, Path("/repo"))
        names = {b["name"] for b in out}
        assert names == {"work/a", "main", "stale-remote"}
        stale = next(b for b in out if b["name"] == "stale-remote")
        assert stale["is_local"] is False
        assert stale["is_remote"] is True
        assert stale["ref"] == "origin/stale-remote"


class TestListWorktrees:
    def test_parses_porcelain_blocks(self) -> None:
        stdout = (
            "worktree /repo\n"
            "HEAD abc123\n"
            "branch refs/heads/main\n"
            "\n"
            "worktree /repo-wt\n"
            "HEAD def456\n"
            "branch refs/heads/feature/x\n"
            "locked\n"
        )
        run_git = _git(stdout=stdout)
        out = consolidate_assemble.list_worktrees(run_git, Path("/repo"))
        assert len(out) == 2
        assert out[0] == {"path": "/repo", "branch": "main", "head": "abc123", "locked": False}
        assert out[1]["path"] == "/repo-wt"
        assert out[1]["branch"] == "feature/x"
        assert out[1]["locked"] is True


class TestBrief:
    def _stub(
        self, monkeypatch, *, branch_lines, worktree_stdout, unique_commits=None, tip_author: str = "me@x", tip_operator: str = ""
    ):
        unique_commits = unique_commits or []

        def run_git(args, cwd, input=None):
            batched = _batched_unique(args, lambda ref: unique_commits, input)
            if batched is not None:
                return batched
            if args[:2] == ["config", "user.email"]:
                return SimpleNamespace(returncode=0, stdout="me@x\n", stderr="")
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return SimpleNamespace(returncode=0, stdout="current\n", stderr="")
            if args[:2] == ["rev-parse", "--verify"]:
                ok = args[2] == "main"
                return SimpleNamespace(returncode=0 if ok else 1, stdout="", stderr="")
            if args == ["branch", "-a"]:
                return SimpleNamespace(returncode=0, stdout=branch_lines, stderr="")
            if args[0] == "for-each-ref":
                names = []
                for raw_line in branch_lines.splitlines():
                    line = raw_line.strip().lstrip("* ").strip()
                    if not line or "->" in line:
                        continue
                    names.append(line[len("remotes/"):] if line.startswith("remotes/") else line)
                return SimpleNamespace(returncode=0, stdout=_refs(*names, email=tip_author, operator=tip_operator), stderr="")
            if args[0] == "branch" and args[1] == "--merged":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[0] == "log" and args[1] == "-1":
                return SimpleNamespace(returncode=0, stdout=f"{tip_author}\n", stderr="")
            if args[0] == "worktree" and args[1] == "list":
                return SimpleNamespace(returncode=0, stdout=worktree_stdout, stderr="")
            if args[0] == "merge-base":
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if args[0] == "status":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        monkeypatch.setattr(consolidate_assemble, "default_run_git", run_git)
        return run_git

    def test_decision_object_shape(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        assert set(do.keys()) == {
            "artifact",
            "preflight",
            "gates",
            "directives",
            "judgment_points",
            "decisions",
            "narration",
            "next_move",
        }

    def test_summary_trims_gates_to_counts_and_judgment_points_to_ids(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  stale\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=["abc123 a commit"],
        )
        full = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        compact = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git, summary=True)
        assert compact["gates"]["branch_count"] == len(full["gates"]["branches"])
        assert "branches" not in compact["gates"] and "relations" not in compact["gates"]
        assert compact["judgment_points"] == [{"id": jp["id"]} for jp in full["judgment_points"]]
        assert all(set(d) <= {"op", "branch"} for d in compact["directives"])
        import json as _json
        assert len(_json.dumps(compact)) < len(_json.dumps(full))

    def test_zero_unique_commits_yields_delete_only_directive_no_judgment(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  stale\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=[],
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        assert {d["cli"] for d in do["directives"]} >= {"delete-only", "fetch-prune"}
        assert not any(jp["id"].startswith("j-absorb-") for jp in do["judgment_points"])

    def test_unique_commits_without_file_data_yield_absorb_point_with_missing_evidence(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  stale\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=["abc123 a commit"],
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        absorb_jps = [jp for jp in do["judgment_points"] if jp["id"] == "j-absorb-stale"]
        assert len(absorb_jps) == 1
        assert absorb_jps[0]["recommendation"] is None
        assert "touch no files" in absorb_jps[0]["evidence"]["missing_evidence"]
        assert absorb_jps[0]["reason"] == "insufficient-evidence"
        cherry_pick_directives = [d for d in do["directives"] if d["id"] == "d-absorb-stale"]
        assert cherry_pick_directives[0]["cli"] == "merge-and-delete"
        assert cherry_pick_directives[0]["depends_on"] == "j-absorb-stale"
        assert not any(d["cli"] == "delete-only" for d in do["directives"])
        skip = next(d for d in absorb_jps[0]["dispositions"] if d["value"] == "skip")
        assert skip["resolves"] == []
        assert do["directives"][0]["cli"] == "fetch-prune"

    def test_inspection_gather_is_one_show_spawn_for_all_branches(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """PINS: one `git show --stat` spawn TOTAL for the whole `brief()`
        call, regardless of stale-branch count -- not one per stale branch.

        History: this test previously asserted `len(show_calls) ==
        len(stale)`, i.e. one spawn PER BRANCH (already a won collapse off
        an earlier per-COMMIT shape). That assertion could not tell a
        genuine global collapse apart from the per-branch shape it was
        pinning, because its fixture only ever exercised a single stale
        branch (`len(stale) == 1` in every case), so `len(show_calls) ==
        len(stale)` was compatible with either design. This version uses
        TWO stale branches with disjoint sha sets specifically so the two
        designs diverge: per-branch would spawn twice here, the global
        collapse spawns once. A git spawn is ~100ms on Windows (DoE
        spawn-cost memo, 2026-08-08); collapsing "per branch" to "per brief
        call" removes a second multiplier the same way the earlier
        per-commit collapse removed the first.

        Attribution argument (why this collapse is safe, unlike the sibling
        `unique_commits`/`branch_reachable` per-branch spawns this file
        keeps): a commit's `git show --stat` block is a pure function of
        that commit alone -- it does not vary with which other revs ride
        alongside it in the same argv, and is unaffected by which branch's
        `current..stale` range surfaced the sha. So `brief()` doesn't need
        `inspect_commits` to know about branches at all: it dedups every
        stale branch's shas into one flat argv, spawns once, and each
        branch fans back out by keying the one shared result dict on its
        own shas. This is asserted below by confirming BOTH branches'
        inspections resolve correct, distinct, byte-identical stat blocks
        from that single spawn.

        Also regression-pins a second leak the two-pass split introduced and
        this test's prior version did not catch: the absorb directive's
        `args` need `ref`, which the pass-1 loop binds (`name, ref =
        entry["name"], entry["ref"]`) but pass 2 does not automatically
        inherit -- an earlier version of the split read whatever `ref`
        pass 1's LAST iteration happened to leave bound, giving every
        branch's absorb directive the SAME (wrong-for-all-but-one) ref, a
        `pytest` pass with silently corrupt directives. `stale-b` here is
        REMOTE-ONLY (`ref == "origin/stale-b"`, distinct from both its own
        `name` and from `stale-a`'s local `ref == "stale-a"`), so a leaked
        single value cannot satisfy both branches' ref assertions below by
        coincidence."""
        calls = []
        stdin_by_call: list[str] = []

        def run_git(args, cwd, input=None):
            batched = _batched_unique(
                args,
                lambda ref: {
                    "stale-a": ["aaa111 first"],
                    "origin/stale-b": ["bbb222 second", "ccc333 third"],
                }[ref],
                input,
            )
            if batched is not None:
                return batched
            if args[:2] == ["config", "user.email"]:
                return SimpleNamespace(returncode=0, stdout="me@x\n", stderr="")
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return SimpleNamespace(returncode=0, stdout="current\n", stderr="")
            if args[:2] == ["rev-parse", "--verify"]:
                ok = args[3] == "main"
                return SimpleNamespace(returncode=0 if ok else 1, stdout="", stderr="")
            if args == ["branch", "-a"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout="* current\n  main\n  stale-a\n  remotes/origin/stale-b\n",
                    stderr="",
                )
            if args[0] == "for-each-ref":
                out = _refs("current", "main", "stale-a", "origin/stale-b")
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if args[0] == "branch" and args[1] == "--merged":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[0] == "log" and args[1] == "-1":
                return SimpleNamespace(returncode=0, stdout="me@x\n", stderr="")
            if args[0] == "worktree" and args[1] == "list":
                return SimpleNamespace(
                    returncode=0, stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n", stderr=""
                )
            if args[0] == "merge-base":
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if args[0] == "status":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        def recording(args, cwd, input=None):
            calls.append(args)
            if input is not None:
                stdin_by_call.append(input)
            return run_git(args, cwd, input)

        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=recording)
        stale = [b for b in do["gates"]["branches"] if b["category"] == "mine-stale"]
        assert len(stale) == 2

        inspect_calls = [args for args in calls if args[:2] == ["log", "--no-walk=unsorted"] and "--stdin" in args]
        assert len(inspect_calls) == 1
        assert stdin_by_call == ["aaa111\nbbb222\nccc333\n"]

        jp_a = next(jp for jp in do["judgment_points"] if jp["id"] == "j-absorb-stale-a")
        jp_b = next(jp for jp in do["judgment_points"] if jp["id"] == "j-absorb-stale-b")
        inspections_a = jp_a["evidence"]["inspections"]
        inspections_b = jp_b["evidence"]["inspections"]
        assert [i["sha"] for i in inspections_a] == ["aaa111"]
        assert [i["sha"] for i in inspections_b] == ["bbb222", "ccc333"]
        for i in inspections_a + inspections_b:
            assert i["stat"].startswith(f"commit {i['sha']}")
            assert i["stat"] == _show_stdout([i["sha"]])

        absorb_a = next(d for d in do["directives"] if d["id"] == "d-absorb-stale-a")
        absorb_b = next(d for d in do["directives"] if d["id"] == "d-absorb-stale-b")
        assert absorb_a["args"] == ["stale-a", "stale-a"]
        assert absorb_b["args"] == ["stale-b", "origin/stale-b", "origin"]

    def test_tip_author_and_branch_reachable_spawns_do_not_grow_with_branch_or_worktree_count(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[list[str]] = []

        def run_git(args, cwd):
            calls.append(list(args))
            batched = _batched_unique(args, lambda ref: [])
            if batched is not None:
                return batched
            if args[:2] == ["config", "user.email"]:
                return SimpleNamespace(returncode=0, stdout="me@x\n", stderr="")
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return SimpleNamespace(returncode=0, stdout="current\n", stderr="")
            if args[:2] == ["rev-parse", "--verify"]:
                ok = args[2] == "main"
                return SimpleNamespace(returncode=0 if ok else 1, stdout="", stderr="")
            if args == ["branch", "-a"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout="* current\n  main\n  other-a\n  other-b\n  other-c\n",
                    stderr="",
                )
            if args[0] == "for-each-ref":
                out = _refs("current", "main", "other-a", "other-b", "other-c")
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if args[:2] == ["merge-base", "--is-ancestor"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[0] == "branch" and args[1] == "--merged":
                return SimpleNamespace(returncode=0, stdout="  other-a\n  other-b\n", stderr="")
            if args[0] == "worktree" and args[1] == "list":
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n"
                        "\n"
                        "worktree /wt-a\nHEAD aaa\nbranch refs/heads/other-a\n"
                        "\n"
                        "worktree /wt-b\nHEAD bbb\nbranch refs/heads/other-b\n"
                    ),
                    stderr="",
                )
            if "status" in args:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)

        for_each_ref_calls = [c for c in calls if c[0] == "for-each-ref"]
        merged_calls = [c for c in calls if c[0] == "branch" and c[1] == "--merged"]
        log_dash1_calls = [c for c in calls if c[0] == "log" and c[1] == "-1"]
        merge_base_calls = [c for c in calls if c[0] == "merge-base"]

        assert len(for_each_ref_calls) == 1
        assert len(merged_calls) == 1
        assert log_dash1_calls == []
        assert merge_base_calls == [["merge-base", "--is-ancestor", "main", "current"]]

        wt_categories = {w["branch"]: w["category"] for w in do["gates"]["worktrees"]}
        assert wt_categories["other-a"] == "stale-absorbed"
        assert wt_categories["other-b"] == "stale-absorbed"

    def test_inspect_commits_on_empty_sha_list_spawns_nothing(self, tmp_path: Path) -> None:
        def run_git(args, cwd):
            raise AssertionError(f"unexpected git call: {args}")

        assert consolidate_assemble.inspect_commits(run_git, tmp_path, []) == ({}, {})

    def test_others_branch_with_commits_is_an_absorb_directive(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  someone-elses\n  remotes/origin/box2\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=["abc123 a commit"],
            tip_author="other@x",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        for name in ("someone-elses", "box2"):
            d = next(d for d in do["directives"] if d["id"] == f"d-absorb-{name}")
            assert d["cli"] == "merge-and-delete"
            branch_report = next(b for b in do["gates"]["branches"] if b["name"] == name)
            assert branch_report["category"] == "others"

    def test_preserve_refs_are_never_listed(self) -> None:
        run_git = _git(stdout="refs/preserve/x\tpreserve/x\ta@x\t\t1\n" + _refs("work/a"))
        assert [r[0] for r in consolidate_assemble.ref_rows(run_git, Path("/repo"))] == ["refs/heads/work/a"]

    def test_cloud_session_branch_with_commits_is_gated_by_absorb_judgment(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  claude/cloud\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=["abc123 a commit"],
            tip_author="noreply@anthropic.com",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        branch_report = next(b for b in do["gates"]["branches"] if b["name"] == "claude/cloud")
        assert branch_report["category"] == "cloud-session"
        assert branch_report["unique_commit_count"] == 1
        assert "j-absorb-claude/cloud" in {j["id"] for j in do["judgment_points"]}
        cloud = [d for d in do["directives"] if "claude/cloud" in d["args"]]
        assert cloud and all(d["depends_on"] == "j-absorb-claude/cloud" for d in cloud)

    def test_cloud_session_branch_without_commits_is_never_deleted_unconditionally(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  claude/cloud\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            tip_author="noreply@anthropic.com",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        jp = next(j for j in do["judgment_points"] if j["id"] == "j-delete-claude/cloud")
        assert {d["value"] for d in jp["dispositions"]} == {"delete", "keep"}
        delete = next(d for d in do["directives"] if d["id"] == "d-delete-claude/cloud")
        assert delete["depends_on"] == "j-delete-claude/cloud"

    def test_cloud_session_tip_stamped_with_my_operator_is_mine_stale(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  claude/cloud\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            tip_author="noreply@anthropic.com",
            tip_operator="me@x",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        branch_report = next(b for b in do["gates"]["branches"] if b["name"] == "claude/cloud")
        assert branch_report["category"] == "mine-stale"
        assert branch_report["operator"] == "me@x"
        delete = next(d for d in do["directives"] if d["id"] == "d-delete-claude/cloud")
        assert delete["depends_on"] is None

    def test_cloud_session_tip_stamped_with_another_operator_stays_gated(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  claude/cloud\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            tip_author="noreply@anthropic.com",
            tip_operator="someone-else@x",
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        branch_report = next(b for b in do["gates"]["branches"] if b["name"] == "claude/cloud")
        assert branch_report["category"] == "cloud-session"
        assert branch_report["operator"] == "someone-else@x"

    def test_directives_are_well_formed_for_apply_base_ordering(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = self._stub(
            monkeypatch,
            branch_lines="* current\n  main\n  stale\n",
            worktree_stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n",
            unique_commits=["abc123 a commit"],
        )
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        directive_ids = {d["id"] for d in do["directives"]}
        for d in do["directives"]:
            dep = d.get("depends_on")
            if isinstance(dep, str) and dep.startswith("d-"):
                assert dep in directive_ids


class TestUniqueCommitsByRef:
    def test_overlapping_branches_get_their_own_reachable_sets(self) -> None:
        # shared tail "c3" is reachable from both tips; "b1" only from b.
        graph = {
            "a": ["a1 one", "c3 shared"],
            "b": ["b1 two", "a1 one", "c3 shared"],
            "empty": [],
        }

        def run_git(args, cwd):
            return _batched_unique(args, lambda ref: graph[ref])

        out = consolidate_assemble.unique_commits_by_ref(run_git, None, "main", ["a", "b", "empty"])
        assert out["a"] == ["a1 one", "c3 shared"]
        assert sorted(out["b"]) == ["a1 one", "b1 two", "c3 shared"]
        assert out["empty"] == []

    def test_spawn_count_does_not_grow_with_branch_count(self) -> None:
        def spawns(n) -> int:
            calls = []

            def run_git(args, cwd):
                calls.append(list(args))
                return _batched_unique(args, lambda ref: [f"{ref}1 x"])

            consolidate_assemble.unique_commits_by_ref(run_git, None, "main", [f"s{i}" for i in range(n)])
            return len(calls)

        assert spawns(1) == spawns(5)


class TestApplyDispatchTable:
    def test_every_brief_directive_cli_resolves_in_the_closed_table(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        run_git = _dispatch(
            {
                ("config", "user.email"): SimpleNamespace(returncode=0, stdout="me@x\n", stderr=""),
                ("rev-parse", "--abbrev-ref"): SimpleNamespace(returncode=0, stdout="current\n", stderr=""),
                ("rev-parse", "--verify"): SimpleNamespace(returncode=0, stdout="", stderr=""),
                ("branch", "-a"): SimpleNamespace(returncode=0, stdout="* current\n  main\n  stale\n", stderr=""),
                ("for-each-ref",): SimpleNamespace(
                    returncode=0, stdout=_refs("current", "main", "stale"), stderr=""
                ),
                ("branch", "--merged"): SimpleNamespace(returncode=0, stdout="", stderr=""),
                ("log", "-1"): SimpleNamespace(returncode=0, stdout="me@x\n", stderr=""),
                ("show",): SimpleNamespace(returncode=0, stdout="1 file changed\n", stderr=""),
                ("worktree", "list"): SimpleNamespace(
                    returncode=0, stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n", stderr=""
                ),
                ("merge-base",): SimpleNamespace(returncode=1, stdout="", stderr=""),
                ("status",): SimpleNamespace(returncode=0, stdout="", stderr=""),
            },
            unique=["abc123 a commit"],
        )
        monkeypatch.setattr(consolidate_assemble, "default_run_git", run_git)
        do = consolidate_assemble.brief(repo_root=tmp_path, run_git=run_git)
        for d in do["directives"]:
            assert d["cli"] in consolidate_apply._CLI_DISPATCH

    def test_no_session_id_is_transport_fail(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

        exit_code, report = consolidate_apply.apply(repo_root=tmp_path)
        assert exit_code == consolidate_apply.APPLY_EXIT_TRANSPORT_FAIL
        assert "error" in report

    def test_apply_runs_end_to_end_with_stubbed_handlers(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "test-session")

        run_git = _dispatch(
            {
                ("config", "user.email"): SimpleNamespace(returncode=0, stdout="me@x\n", stderr=""),
                ("rev-parse", "--abbrev-ref"): SimpleNamespace(returncode=0, stdout="current\n", stderr=""),
                ("rev-parse", "--verify"): SimpleNamespace(returncode=1, stdout="", stderr=""),
                ("branch", "-a"): SimpleNamespace(returncode=0, stdout="* current\n  stale\n", stderr=""),
                ("for-each-ref",): SimpleNamespace(returncode=0, stdout=_refs("current", "stale"), stderr=""),
                ("branch", "--merged"): SimpleNamespace(returncode=0, stdout="", stderr=""),
                ("log", "-1"): SimpleNamespace(returncode=0, stdout="me@x\n", stderr=""),
                ("worktree", "list"): SimpleNamespace(
                    returncode=0, stdout=f"worktree {tmp_path}\nHEAD abc\nbranch refs/heads/current\n", stderr=""
                ),
                ("status",): SimpleNamespace(returncode=0, stdout="", stderr=""),
            }
        )
        monkeypatch.setattr(consolidate_assemble, "default_run_git", run_git)

        for name in list(consolidate_apply._CLI_DISPATCH):
            monkeypatch.setitem(
                consolidate_apply._CLI_DISPATCH, name, lambda args, repo_root, _n=name: {"cli": _n}
            )

        exit_code, report = consolidate_apply.apply(repo_root=tmp_path)
        assert exit_code == consolidate_apply.APPLY_EXIT_OK
        assert "d-delete-stale" in report["landed"]
        assert "d-fetch-prune" in report["landed"]


def _no_live_holder(monkeypatch) -> None:
    from coordinator_core.consolidate_assemble import live_holders as lh

    monkeypatch.setattr(lh, "live_holders", lambda run_git, root, names: {n: [] for n in names})


class TestDeleteBranchLocalLeg:

    def _recorder(self, local_exists: bool):
        calls: list[list[str]] = []

        def run_git(args, cwd) -> SimpleNamespace:
            calls.append(list(args))
            if args[0] == "show-ref":
                return SimpleNamespace(returncode=0 if local_exists else 1, stdout="", stderr="")
            if args[0] == "branch" and not local_exists:
                return SimpleNamespace(returncode=1, stdout="", stderr="error: branch not found")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return calls, run_git

    def test_remote_only_branch_skips_local_delete(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls, run_git = self._recorder(local_exists=False)
        monkeypatch.setattr(consolidate_apply, "_run_git", run_git)
        _no_live_holder(monkeypatch)

        detail = consolidate_apply._delete_branch("remote-only", True, tmp_path)

        assert detail["local_deleted"] is None
        assert detail["remote_deleted"] == "remote-only"
        assert not any(c[0] == "branch" for c in calls)
        assert ["push", "origin", "--delete", "remote-only"] in calls

    def test_local_branch_still_deletes_locally(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls, run_git = self._recorder(local_exists=True)
        monkeypatch.setattr(consolidate_apply, "_run_git", run_git)
        _no_live_holder(monkeypatch)

        detail = consolidate_apply._delete_branch("has-local", False, tmp_path)

        assert detail["local_deleted"] == "has-local"
        assert ["branch", "-D", "has-local"] in calls


class TestMainBriefTransportFailure:

    def test_transport_failure_leaves_stdout_empty(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        def _boom():
            raise RuntimeError("git binary not found")

        monkeypatch.setattr(consolidate_assemble, "brief", _boom)

        exit_code = consolidate_assemble.main(["brief"])

        captured = capsys.readouterr()
        assert exit_code == consolidate_assemble.EXIT_TRANSPORT_FAIL
        assert captured.out == ""
        assert "git binary not found" in captured.err
