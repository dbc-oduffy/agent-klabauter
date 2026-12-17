"""A land ref diverged from upstream (a conflicting merge) gets an isolated-checkout remedy filtered against foreign dirty paths; the halt record never advances it."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import terminal_commit, upstream_behind
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import commit, git, give_upstream, origin_advances, world  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-06-group-em-capacity-release-a6a3f9-20261208T215612-39746b"


def _diverge(root: Path, base: Path, upstream_file: str = "theirs.txt") -> None:
    origin = give_upstream(root, base)
    (root / upstream_file).write_text("local clash\n", encoding="utf-8", newline="\n")
    git(root, "add", upstream_file)
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "mine")
    origin_advances(root, origin, base, upstream_file)


def test_a_diverged_ref_names_the_isolated_checkout_route_and_keeps_the_ledger(world) -> None:
    root, base = world
    _diverge(root, base)
    verdict = upstream_behind.check(root, RUN)
    assert verdict.state == upstream_behind.DIVERGED and (verdict.ahead, verdict.behind) == (1, 1)
    assert verdict.remedy["routes"][0] == "isolated-checkout"
    assert "never in the shared worktree" in verdict.refusal and "requirement ledger" in verdict.refusal and RUN in verdict.refusal


def test_a_foreign_dirty_path_the_reconcile_touches_removes_the_shared_tree_route(world) -> None:
    root, base = world
    _diverge(root, base)
    (root / "theirs.txt").write_text("foreign dirty edit\n", encoding="utf-8")
    verdict = upstream_behind.check(root, RUN)
    assert verdict.remedy["routes"] == ["isolated-checkout"]
    assert "theirs.txt" in verdict.remedy["collisions"]


def test_an_unrelated_dirty_path_leaves_the_shared_tree_route_offered(world) -> None:
    root, base = world
    _diverge(root, base)
    (root / "elsewhere.txt").write_text("dirty\n", encoding="utf-8")
    assert upstream_behind.check(root, RUN).remedy["routes"] == ["isolated-checkout", "shared-tree"]


def test_with_no_run_and_a_collision_every_route_collides_and_the_halt_names_the_paths(world) -> None:
    root, base = world
    _diverge(root, base)
    (root / "theirs.txt").write_text("foreign dirty edit\n", encoding="utf-8")
    remedy = upstream_behind.diverged_remedy(root, "refs/remotes/origin/" + git(root, "rev-parse", "--abbrev-ref", "HEAD"), "origin", None)
    assert remedy["routes"] == []
    assert "theirs.txt" in remedy["next_action"] and "collides" in remedy["next_action"]


def test_a_halted_record_call_on_a_diverged_ref_defers_with_the_remedy_and_adds_no_commit(world) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM

    root, base = world
    _diverge(root, base)
    (root / "theirs.txt").write_text("foreign dirty edit\n", encoding="utf-8")
    before = git(root, "rev-parse", "HEAD")
    reply = terminal_commit._handler(
        {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "x"}},
        repo_root=root / ".git",
    )
    assert reply["committed"] is False and reply["deferred"] == "land-ref-diverged"
    assert (reply["land_ref_ahead"], reply["land_ref_behind"]) == (1, 1)
    assert reply["remedy"]["routes"] == ["isolated-checkout"] and "theirs.txt" in reply["remedy"]["collisions"]
    assert reply["next_action"] == reply["remedy"]["next_action"]
    assert git(root, "rev-parse", "HEAD") == before
    assert git(root, "rev-list", "--count", "@{u}..HEAD") == "1"


def test_the_check_itself_never_moves_the_ref(world) -> None:
    root, base = world
    _diverge(root, base)
    before = git(root, "rev-parse", "HEAD")
    assert upstream_behind.check(root, RUN).ahead == 1
    assert git(root, "rev-parse", "HEAD") == before


def _isolated_checkout(root: Path, base: Path, name: str = "iso") -> Path:
    origin = base / "origin.git"
    iso = base / name
    git(base, "clone", "-q", str(origin), str(iso))
    git(iso, "config", "user.email", "t@example.com")
    git(iso, "config", "user.name", "t")
    git(iso, "config", "core.autocrlf", "false")
    return iso


def test_reconcile_in_checkout_rebases_the_runs_commits_there_and_leaves_the_shared_tree_alone(world) -> None:
    root, base = world
    origin = give_upstream(root, base)
    iso = _isolated_checkout(root, base)
    commit(iso, "run-own.txt")
    origin_advances(root, origin, base, "theirs.txt")
    git(iso, "fetch", "-q", "origin")
    shared_head = git(root, "rev-parse", "HEAD")
    reply = upstream_behind.reconcile_in_checkout(iso, root)
    assert reply["reconciled"] is True and reply["method"] == "rebase" and (reply["ahead"], reply["behind"]) == (1, 0)
    assert git(iso, "rev-list", "--count", "@{u}..HEAD") == "1" and (iso / "theirs.txt").exists()
    assert git(root, "rev-parse", "HEAD") == shared_head


def test_reconcile_refuses_the_shared_worktree_and_a_conflict_leaves_the_checkout_unchanged(world) -> None:
    root, base = world
    origin = give_upstream(root, base)
    assert upstream_behind.reconcile_in_checkout(root, root)["refused"] == "shared-worktree"
    iso = _isolated_checkout(root, base)
    (iso / "clash.txt").write_text("mine\n", encoding="utf-8")
    git(iso, "add", "clash.txt")
    git(iso, "commit", "-q", "-m", "mine")
    origin_advances(root, origin, base, "clash.txt")
    git(iso, "fetch", "-q", "origin")
    before = git(iso, "rev-parse", "HEAD")
    reply = upstream_behind.reconcile_in_checkout(iso, root)
    assert reply["reconciled"] is False and reply["refused"] == "reconcile-conflict" and reply["conflicts"] == ["clash.txt"]
    assert git(iso, "rev-parse", "HEAD") == before and git(iso, "status", "--porcelain") == ""


def test_the_remedys_next_action_is_the_resume_op_call_naming_the_checkout(world, monkeypatch) -> None:
    import json

    root, base = world
    _diverge(root, base)
    iso = _isolated_checkout(root, base)
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, "_read_rec", lambda r, rid: {"script_path": str(iso / "run.mjs")})
    action = upstream_behind.check(root, RUN).remedy["next_action"]
    call = action.split("dispatch.resume_paused '", 1)[1].split("'", 1)[0]
    assert json.loads(call) == {"run_id": RUN, "reconcile_checkout": str(iso)}


def test_the_real_resume_entry_point_reconciles_in_the_checkout_keeps_the_ledger_and_leaves_the_shared_ref(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halted_run, halted_record_deferred
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, record_dir
    from coordinator_core.ops.dispatch_emit.tests.test_halt_pauses import BASE, REL

    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = give_upstream(root, tmp_path)
    iso = _isolated_checkout(root, tmp_path)
    commit(iso, "run-own.txt")
    commit(root, "shared-own.txt")
    origin_advances(root, origin, tmp_path, "theirs.txt")
    git(iso, "fetch", "-q", "origin")
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "s.yaml").write_text("x: 1\n", encoding="utf-8")
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)
    ledger = rd / "requirements.md"
    ledger.write_text("R5 (2026-12-08T21:57:09Z):\n> keep me\n", encoding="utf-8")
    ledger_before = ledger.read_text(encoding="utf-8")

    def compose(r, run_id):
        (record_dir(r, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})
    halted = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "x"}}
    deferred = terminal_commit._handler(halted, repo_root=root / ".git")
    assert deferred["deferred"] == "land-ref-diverged" and halted_record_deferred.pending(root, RUN) == halted
    shared_head, shared_ahead = git(root, "rev-parse", "HEAD"), git(root, "rev-list", "--count", "@{u}..HEAD")

    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, "_read_rec", lambda r, rid, **kw: {"script_path": str(iso / "run.mjs")})
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    git(stranger, "init", "-q")
    refused = halt_pauses._resume_paused_handler({"run_id": RUN, "reconcile_checkout": str(stranger)}, root / ".git")
    assert refused["exit_code"] == 1 and "not the run's recorded isolated checkout" in refused["error"]

    reply = halt_pauses._resume_paused_handler({"run_id": RUN, "reconcile_checkout": str(iso)}, root / ".git")

    assert reply["exit_code"] == 0, reply
    assert reply["reconciled"]["method"] == "rebase" and (reply["reconciled"]["ahead"], reply["reconciled"]["behind"]) == (1, 0)
    assert git(iso, "rev-list", "--count", "@{u}..HEAD") == "1"
    assert git(root, "rev-parse", "HEAD") == shared_head and git(root, "rev-list", "--count", "@{u}..HEAD") == shared_ahead
    assert ledger.read_text(encoding="utf-8") == ledger_before
    assert reply["reconciled"]["records"]["deferred"] == "land-ref-diverged"
    assert halted_record_deferred.pending(root, RUN) == halted

    calls: list = []
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    monkeypatch.setattr(halted_record_commit, "commit_halted_record", lambda wt, rr, p: calls.append(p) or {"committed": True, "sha": "a" * 40})
    git(root, "reset", "-q", "--hard", "@{u}")
    assert halted_record_deferred.flush(root, root / ".git", RUN)["committed"] is True
    assert calls == [halted] and halted_record_deferred.pending(root, RUN) is None


def test_a_resume_naming_the_shared_worktree_as_the_checkout_is_refused(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.tests.test_halt_pauses import BASE, REL

    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    commit(root, "seed")
    (root / "state" / "sizings").mkdir(parents=True)
    halted_run.write_halt_marker(record_dir(root, RUN), halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)
    reply = halt_pauses._resume_paused_handler({"run_id": RUN, "reconcile_checkout": str(root)}, root / ".git")
    assert reply["exit_code"] == 1 and "shared-worktree" in reply["error"]


def test_a_non_mutating_check_of_a_behind_only_ref_reports_behind_and_moves_nothing(world) -> None:
    root, base = world
    origin = give_upstream(root, base)
    origin_advances(root, origin, base, "theirs.txt")
    before = git(root, "rev-parse", "HEAD")
    verdict = upstream_behind.check(root, RUN, mutate=False)
    assert verdict.state == upstream_behind.BEHIND and verdict.behind == 1
    assert git(root, "rev-parse", "HEAD") == before
    assert upstream_behind.check(root, RUN).state == upstream_behind.FAST_FORWARDED
