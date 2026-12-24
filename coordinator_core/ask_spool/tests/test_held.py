"""held: hold/evaluate/rehold and the commit_landed cache against real spool files and real git repos."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held, record
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import blocker_check, halt_split_tree, pending_oracle, stage_wait

pytestmark = pytest.mark.complete

OWNER = "ask-20261123T084702-0bac9d"
SIZING = "state/sizings/owner.yaml"
DEAD_HALT = "dependents_unstarted"


def _git(repo: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def _commit(repo: Path, rel: str, text: str = "x") -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text + os.urandom(4).hex(), encoding="utf-8")
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", f"add {rel}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _commit(root, "seed.txt")
    return root


@pytest.fixture(autouse=True)
def _no_gem_notice(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text))
    return sent


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = held._run_git

    def spy(root, args):
        calls.append(list(args))
        return real(root, args)

    monkeypatch.setattr(held, "_run_git", spy)
    return calls


def _payload(sizing: str = "state/sizings/a.yaml", tuid: str = "tu1") -> dict:
    return {
        "session_id": "s1",
        "tool_use_id": tuid,
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": sizing}},
    }


def _marker(root: Path, run_id: str = OWNER, **fields: object) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps(fields), encoding="utf-8")


def _header(repo: Path, sid: str) -> dict:
    return record.read_entry(record.entry_path(str(repo), sid))[0]


def _state(repo: Path, sid: str) -> str:
    return held.evaluate(repo, _header(repo, sid))


def test_header_extra_joins_the_header_and_never_overrides_a_base_key(tmp_path: Path) -> None:
    sid, created = record.spool_ask(
        str(tmp_path), b"{}", session_id="s1", tool_use_id="t", reason="engine_unreachable",
        header_extra={"queued": True, "reason": "forged", "spool_id": "forged"},
    )
    header = record.read_entry(record.entry_path(str(tmp_path), sid))[0]
    assert created and header["queued"] is True
    assert (header["reason"], header["spool_id"]) == ("engine_unreachable", sid)


def test_hold_writes_one_pending_entry_with_the_hold_in_its_header(repo) -> None:
    fire = {"backend": "codex", "executor": "x", "notify_to": "n", "caller_session_id": "c", "private_engine": False}
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1", fire=fire, now=1000.0)
    header, raw = record.read_entry(record.entry_path(str(repo), sid))
    assert header["queued"] is True
    assert header["typed_blockers"] == [{"kind": "run_end", "ref": OWNER}]
    assert (header["on_blocker_dead"], header["held_at"], header["fire"]) == ("surface", 1000.0, fire)
    assert json.loads(raw)["tool_input"]["args"]["sizing"] == "state/sizings/a.yaml"
    assert held.held_entries(repo) == [(sid, header)]
    assert record.list_pending(str(repo)) == [sid]


def test_hold_refuses_an_empty_blocker_set_and_a_bad_dead_policy(repo) -> None:
    with pytest.raises(ValueError):
        held.hold(repo, _payload(), [], session_id="s1")
    with pytest.raises(ValueError):
        held.hold(repo, _payload(), [OWNER], session_id="s1", on_blocker_dead="shrug")
    assert record.list_pending(str(repo)) == []


def test_hold_on_a_pending_twin_holds_it_and_a_held_twin_keeps_its_first_blockers(repo) -> None:
    plain, _ = record.spool_ask(
        str(repo), json.dumps(_payload()).encode(), session_id="s1", tool_use_id="tu1", reason="engine_unreachable"
    )
    assert "queued" not in _header(repo, plain)
    assert held.hold(repo, _payload(tuid="tu2"), [OWNER], session_id="s2") == plain
    assert _header(repo, plain)["typed_blockers"][0]["ref"] == OWNER
    assert held.hold(repo, _payload(tuid="tu3"), ["ask-other"], session_id="s3") == plain
    assert [b["ref"] for b in _header(repo, plain)["typed_blockers"]] == [OWNER]
    assert record.list_pending(str(repo)) == [plain]


def test_resubmission_after_a_withdrawn_or_minted_twin_queues_a_new_entry(repo) -> None:
    first = held.hold(repo, _payload(), [OWNER], session_id="s1")
    assert record.withdraw(str(repo), first, "gone")["withdrawn"]
    second = held.hold(repo, _payload(), [OWNER], session_id="s1")
    assert second != first and _header(repo, second)["queued"] is True
    assert record.claim(str(repo), second)
    record.mark_minted(str(repo), second)
    third = held.hold(repo, _payload(), [OWNER], session_id="s1")
    assert third not in (first, second) and record.list_pending(str(repo)) == [third]


def test_evaluate_held_ready_and_dead_surface_then_flag_removal_releases(repo, _no_gem_notice) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "run_landed", "ref": OWNER}], session_id="s1")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _state(repo, sid) == held.HELD
    _marker(repo, status="halted", sizing_rel=SIZING, halted=DEAD_HALT)
    flag = pending_oracle.flag_path(repo, sid, held.FLAG_ROW)
    assert not flag.exists()
    assert _state(repo, sid) == held.DEAD
    assert flag.exists() and json.loads(flag.read_text())["kind"] == "pending_oracle"
    assert len(_no_gem_notice) == 1
    assert _state(repo, sid) == held.DEAD and len(_no_gem_notice) == 1
    assert record.list_pending(str(repo)) == [sid]
    flag.unlink()
    assert _state(repo, sid) == held.READY
    assert _state(repo, sid) == held.READY


def test_a_ledger_check_halt_that_withholds_nothing_is_dead_and_one_that_withholds_holds(repo, _no_gem_notice) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "run_landed", "ref": OWNER}], session_id="s1")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="ledger-check", run_artifacts={"withheld": {"a.py": "red"}})
    assert _state(repo, sid) == held.HELD
    _marker(repo, status="halted", sizing_rel=SIZING, halted="ledger-check")
    assert _state(repo, sid) == held.DEAD


def test_a_closed_flag_releases_like_a_removed_one(repo) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "run_landed", "ref": OWNER}], session_id="s1")
    _marker(repo, status="halted", sizing_rel=SIZING, halted=DEAD_HALT)
    assert _state(repo, sid) == held.DEAD
    flag = pending_oracle.flag_path(repo, sid, held.FLAG_ROW)
    flag.with_name(flag.name[: -len(".json")] + ".closed").write_text("closed\n")
    assert _state(repo, sid) == held.READY


def test_on_blocker_dead_proceed_releases_without_a_flag(repo) -> None:
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1", on_blocker_dead="proceed")
    _marker(repo, status="halted", sizing_rel=SIZING, halted=DEAD_HALT)
    assert _state(repo, sid) == held.READY
    assert not pending_oracle.flag_path(repo, sid, held.FLAG_ROW).exists()


def test_all_blockers_must_clear_and_an_unknown_kind_stays_held(repo) -> None:
    sid = held.hold(repo, _payload(), [OWNER, {"kind": "file_state", "ref": "ready.txt"}], session_id="s1")
    assert _state(repo, sid) == held.HELD
    (repo / "ready.txt").write_text("x")
    assert _state(repo, sid) == held.READY
    assert held.evaluate(repo, {"spool_id": "x", "typed_blockers": [{"kind": "bogus", "ref": "r"}]}) == held.HELD


def test_a_held_entry_has_no_deadline(repo) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "file_state", "ref": "never.txt"}], session_id="s1", now=1.0)
    assert _state(repo, sid) == held.HELD


def test_a_spool_ref_blocker_follows_its_entry_to_the_run_it_minted(repo) -> None:
    ahead = held.hold(repo, _payload("state/sizings/ahead.yaml"), [{"kind": "file_state", "ref": "gate.txt"}], session_id="s1")
    behind = held.hold(repo, _payload("state/sizings/behind.yaml"), [f"spool:{ahead}"], session_id="s2")
    behind_blockers = [{"kind": "run_end", "ref": f"spool:{ahead}"}]
    assert _header(repo, behind)["typed_blockers"] == behind_blockers
    assert _state(repo, behind) == held.HELD
    record.claim(str(repo), ahead)
    assert _state(repo, behind) == held.HELD
    record.mark_minted(str(repo), ahead)
    assert _state(repo, behind) == held.HELD
    minted = Path(record.entry_path(str(repo), ahead, record.MINTED_SUFFIX))
    header, payload = record.read_entry(str(minted))
    minted.write_bytes(json.dumps({**header, "run_id": OWNER}).encode() + b"\n" + payload)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _state(repo, behind) == held.HELD
    (repo / "state" / "warp" / OWNER / "halted.json").unlink()
    assert _state(repo, behind) == held.READY


def test_a_withdrawn_spool_blocker_is_dead_and_flagged_on_the_waiting_entry(repo) -> None:
    ahead = held.hold(repo, _payload("state/sizings/ahead.yaml"), [OWNER], session_id="s1")
    behind = held.hold(repo, _payload("state/sizings/behind.yaml"), [f"spool:{ahead}"], session_id="s2")
    record.withdraw(str(repo), ahead, "no longer wanted")
    assert _state(repo, behind) == held.DEAD
    assert pending_oracle.flag_path(repo, behind, held.FLAG_ROW).exists()


def test_rehold_fills_the_release_context_and_never_writes_the_entry(repo) -> None:
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1")
    before = Path(record.entry_path(str(repo), sid)).read_bytes()
    assert held.rehold([OWNER]) is False and held.current_release() is None
    with held.releasing(str(repo), sid) as ctx:
        assert held.current_release() is ctx
        assert held.rehold([{"kind": "run_end", "ref": "ask-live"}], on_blocker_dead="proceed") is True
        with held.releasing(str(repo), "inner") as inner:
            assert held.current_release() is inner and inner.blockers is None
        assert held.current_release() is ctx
    assert held.current_release() is None
    assert ctx.blockers == [{"kind": "run_end", "ref": "ask-live"}]
    assert ctx.on_blocker_dead == "proceed" and ctx.spool_id == sid
    assert Path(record.entry_path(str(repo), sid)).read_bytes() == before


def test_head_sha_reads_files_for_a_branch_a_packed_ref_and_a_detached_head(repo, monkeypatch) -> None:
    ref_file = next(iter((repo / ".git" / "refs" / "heads").glob("*")))
    sha = ref_file.read_text().strip()
    with monkeypatch.context() as quiet:
        quiet.setattr(subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
        assert held.head_sha(repo) == sha
    _git(repo, "pack-refs", "--all")
    assert not ref_file.exists() and held.head_sha(repo) == sha
    _git(repo, "checkout", "-q", "--detach")
    assert held.head_sha(repo) == sha


def test_commit_landed_path_clears_on_a_commit_never_on_an_uncommitted_edit(repo, git_calls) -> None:
    base = held.head_sha(repo)
    sid = held.hold(repo, _payload(), [{"kind": "commit_landed", "ref": "docs/a.md"}], session_id="s1", now=1000.0)
    blocker = _header(repo, sid)["typed_blockers"][0]
    assert blocker["base"] == base
    assert blocker_check.evaluate(repo, blocker).state == "pending"
    assert held.refresh_commits(repo, now=1000.0) is False and git_calls == []
    assert blocker_check.evaluate(repo, blocker).state == "live"
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("edit")
    _git(repo, "add", "--", "docs/a.md")
    assert held.refresh_commits(repo, now=1100.0) is False and git_calls == []
    assert _state(repo, sid) == held.HELD
    _git(repo, "reset", "-q", "--", "docs/a.md")
    other = _commit(repo, "other.txt")
    assert held.refresh_commits(repo, now=1200.0) is True
    assert len(git_calls) == 1 and git_calls[0][:1] == ["log"]
    assert _state(repo, sid) == held.HELD
    landed = _commit(repo, "docs/a.md")
    assert landed != other
    assert held.refresh_commits(repo, now=1300.0) is True
    verdict = blocker_check.evaluate(repo, blocker)
    assert (verdict.state, verdict.payload) == ("cleared", {"sha": landed})
    assert _state(repo, sid) == held.READY


def test_commit_landed_a_directory_ref_clears_on_a_commit_beneath_it(repo) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "commit_landed", "ref": "docs"}], session_id="s1", now=1000.0)
    held.refresh_commits(repo, now=1000.0)
    _commit(repo, "docsx/near.md")
    held.refresh_commits(repo, now=1100.0)
    assert _state(repo, sid) == held.HELD
    _commit(repo, "docs/deep/b.md")
    held.refresh_commits(repo, now=1200.0)
    assert _state(repo, sid) == held.READY


def test_an_unchanged_head_with_no_new_blocker_spawns_nothing(repo, git_calls, monkeypatch) -> None:
    for n in range(5):
        held.hold(repo, _payload(f"state/sizings/{n}.yaml"), [{"kind": "commit_landed", "ref": f"p{n}.txt"}], session_id="s", now=1000.0)
    held.refresh_commits(repo, now=1000.0)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
    for tick in range(1, 6):
        assert held.refresh_commits(repo, now=1000.0 + 100 * tick) is False
    assert git_calls == []


def test_a_moved_head_waits_out_the_sixty_second_throttle(repo, git_calls) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "commit_landed", "ref": "t.txt"}], session_id="s", now=1000.0)
    held.refresh_commits(repo, now=1000.0)
    _commit(repo, "t.txt")
    assert held.refresh_commits(repo, now=1030.0) is False and git_calls == []
    assert _state(repo, sid) == held.HELD
    assert held.refresh_commits(repo, now=1061.0) is True
    assert _state(repo, sid) == held.READY


def test_two_bases_where_the_newer_contains_the_olders_commit_cost_one_log(repo, git_calls) -> None:
    older = held.hold(repo, _payload("state/sizings/old.yaml"), [{"kind": "commit_landed", "ref": "a.txt"}], session_id="s", now=1000.0)
    first = _commit(repo, "a.txt")
    newer = held.hold(repo, _payload("state/sizings/new.yaml"), [{"kind": "commit_landed", "ref": "a.txt"}], session_id="s", now=2000.0)
    assert _header(repo, newer)["typed_blockers"][0]["base"] == first
    _commit(repo, "b.txt")
    assert held.refresh_commits(repo, now=3000.0) is True
    assert len(git_calls) == 1
    assert _state(repo, older) == held.READY
    assert _state(repo, newer) == held.HELD
    _commit(repo, "a.txt")
    held.refresh_commits(repo, now=4000.0)
    assert _state(repo, newer) == held.READY


def test_a_base_the_oldest_cannot_cut_is_judged_by_its_own_log(repo, git_calls) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    side = _commit(repo, "side.txt")
    _git(repo, "checkout", "-q", "-")
    main_base = held.head_sha(repo)
    older = held.hold(repo, _payload("state/sizings/a.yaml"), [{"kind": "commit_landed", "ref": "x.txt", "base": side, "base_at": 1.0}], session_id="s", now=1.0)
    newer = held.hold(repo, _payload("state/sizings/b.yaml"), [{"kind": "commit_landed", "ref": "x.txt", "base": main_base, "base_at": 2.0}], session_id="s", now=2.0)
    _commit(repo, "x.txt")
    assert held.refresh_commits(repo, now=5000.0) is True
    assert len(git_calls) == 2 and all(c[0] == "log" for c in git_calls)
    assert _state(repo, older) == held.READY and _state(repo, newer) == held.READY


def test_sha_blocker_clears_on_an_ancestor_and_stays_live_when_missing_or_unmerged(repo, git_calls) -> None:
    ancestor = held.head_sha(repo)
    _git(repo, "checkout", "-q", "-b", "side")
    unmerged = _commit(repo, "side.txt")
    _git(repo, "checkout", "-q", "-")
    absent = "b" * 40
    sids = {
        name: held.hold(repo, _payload(f"state/sizings/{name}.yaml"), [{"kind": "commit_landed", "ref": sha}], session_id="s", now=1.0)
        for name, sha in (("anc", ancestor), ("side", unmerged), ("gone", absent))
    }
    assert held.refresh_commits(repo, now=1000.0) is True
    assert [c[0] for c in git_calls] == ["rev-list", "rev-list"]
    assert _state(repo, sids["anc"]) == held.READY
    assert _state(repo, sids["side"]) == held.HELD
    assert _state(repo, sids["gone"]) == held.HELD
    _git(repo, "merge", "-q", "--no-edit", "side")
    held.refresh_commits(repo, now=2000.0)
    assert _state(repo, sids["side"]) == held.READY
    assert _state(repo, sids["gone"]) == held.HELD


def test_a_new_blocker_forces_a_refresh_inside_the_throttle(repo, git_calls) -> None:
    held.hold(repo, _payload("state/sizings/a.yaml"), [{"kind": "commit_landed", "ref": "z.txt"}], session_id="s", now=1000.0)
    held.refresh_commits(repo, now=1000.0)
    old = held.head_sha(repo)
    _commit(repo, "z2.txt")
    sid = held.hold(repo, _payload("state/sizings/b.yaml"), [{"kind": "commit_landed", "ref": old}], session_id="s", now=1010.0)
    assert held.refresh_commits(repo, now=1010.0) is True
    assert [c[0] for c in git_calls] == ["rev-list", "rev-list"]
    assert _state(repo, sid) == held.READY


def test_a_parked_stage_wait_record_is_judged_by_the_same_cache(repo) -> None:
    tip = held.head_sha(repo)
    stage_wait.park(repo, "waiter", [{"kind": "commit_landed", "ref": tip}], ["a.py"])
    assert held.refresh_commits(repo, now=1000.0) is False
    verdict = blocker_check.evaluate(repo, {"kind": "commit_landed", "ref": tip})
    assert (verdict.state, verdict.payload) == ("cleared", {"sha": tip})


def test_a_blocker_naming_another_repo_is_judged_in_that_repos_cache(repo, tmp_path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    base = _commit(other, "seed.txt")
    blocker = {"kind": "commit_landed", "ref": "n.txt", "base": base, "base_at": 1.0, "repo": str(other)}
    sid = held.hold(repo, _payload(), [blocker], session_id="s", now=1.0)
    held.refresh_commits(repo, now=1000.0)
    assert _state(repo, sid) == held.HELD
    _commit(other, "n.txt")
    held.refresh_commits(repo, now=2000.0)
    assert _state(repo, sid) == held.READY
    assert blocker_check.commit_cache_path(other).exists()


def test_a_linked_worktree_resolves_its_git_dir_and_reflog(repo, tmp_path) -> None:
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))
    assert (linked / ".git").is_file() and held.head_sha(linked) == held.head_sha(repo)
    sid = held.hold(linked, _payload(), [{"kind": "commit_landed", "ref": "w.txt"}], session_id="s", now=1.0)
    held.refresh_commits(linked, now=1000.0)
    before = held.git_signature(linked)
    _commit(linked, "w.txt")
    assert held.git_signature(linked) != before
    held.refresh_commits(linked, now=2000.0)
    assert _state(linked, sid) == held.READY


def test_a_missing_reflog_falls_back_to_head_ref_and_packed_refs(repo) -> None:
    (repo / ".git" / "logs" / "HEAD").unlink()
    before = held.git_signature(repo)
    assert before and before[-1] == held.head_sha(repo)
    _commit(repo, "after.txt")
    assert held.git_signature(repo) != before


def test_commit_landed_refs_are_validated_at_hold(repo) -> None:
    for ref in ("../escape", "/abs/path", "C:/win", "."):
        with pytest.raises(ValueError):
            held.hold(repo, _payload(), [{"kind": "commit_landed", "ref": ref}], session_id="s")
    assert record.list_pending(str(repo)) == []


def _run_json(root: Path, run_id: str, sizing_rel: str, base: str = "state/warp") -> None:
    run_dir = root / base / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")


def test_waiting_runs_maps_a_held_entry_to_every_run_of_its_sizing(repo) -> None:
    held.hold(repo, _payload("./state/sizings/a.yaml"), [OWNER, {"kind": "commit_landed", "ref": "x.py"}], session_id="s1")
    _run_json(repo, "ask-1", "state/sizings/a.yaml")
    _run_json(repo, "ask-2", str(repo / "state" / "sizings" / "a.yaml"), base="scratch/warp")
    _run_json(repo, "ask-3", "state/sizings/other.yaml")
    assert held.waiting_runs(repo) == {"ask-1": (OWNER,), "ask-2": (OWNER,)}


def test_waiting_runs_ignores_unheld_and_unresolvable_entries(repo) -> None:
    from coordinator_core.ask_spool import record as rec

    rec.spool_ask(str(repo), json.dumps(_payload()).encode(), session_id="s", tool_use_id="t", reason="r", spooled_at=1.0)
    held.hold(repo, _payload("state/sizings/b.yaml"), [OWNER], session_id="s1")
    held.hold(repo, _payload("state/sizings/c.yaml", "tu2"), [{"kind": "commit_landed", "ref": "x.py"}], session_id="s1")
    _run_json(repo, "ask-1", "state/sizings/a.yaml")
    _run_json(repo, "ask-3", "state/sizings/c.yaml")
    assert held.waiting_runs(repo) == {}


def test_waiting_on_agrees_with_waiting_runs_and_never_lists_the_run_dirs(repo, monkeypatch) -> None:
    held.hold(repo, _payload("./state/sizings/a.yaml"), [OWNER], session_id="s1")
    held.hold(repo, _payload("state/sizings/b.yaml", "tu2"), [{"kind": "run_end", "ref": "ask-other"}], session_id="s1")
    _run_json(repo, "ask-1", "state/sizings/a.yaml")
    _run_json(repo, "ask-2", str(repo / "state" / "sizings" / "a.yaml"), base="scratch/warp")
    _run_json(repo, "ask-3", "state/sizings/other.yaml")
    for n in range(300):
        _run_json(repo, f"ask-bulk-{n}", f"state/sizings/bulk-{n}.yaml")
    expected = held.waiting_runs(repo)
    assert expected == {"ask-1": (OWNER,), "ask-2": (OWNER,)}

    def no_listing(self):
        raise AssertionError(f"waiting_on listed {self}")

    monkeypatch.setattr(Path, "iterdir", no_listing)
    for run_id in ("ask-1", "ask-2", "ask-3", "ask-bulk-7", "ask-missing"):
        assert held.waiting_on(repo, run_id) == expected.get(run_id, ())


def test_waiting_on_reads_only_the_held_entries_and_the_one_run_record(repo, monkeypatch) -> None:
    held.hold(repo, _payload("state/sizings/a.yaml"), [OWNER], session_id="s1")
    _run_json(repo, "ask-1", "state/sizings/a.yaml")
    for n in range(300):
        _run_json(repo, f"ask-bulk-{n}", "state/sizings/a.yaml" if n == 299 else f"state/sizings/bulk-{n}.yaml")
    reads: list = []
    real = Path.read_text

    def spy(self, *args, **kwargs):
        if self.name == "run.json":
            reads.append(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    assert held.waiting_on(repo, "ask-1") == (OWNER,)
    assert set(reads) == {"ask-1"}


def test_an_entry_held_behind_a_halted_run_releases_on_the_halt_not_only_on_landing(repo) -> None:
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="some_other_halt")
    assert _state(repo, sid) == held.READY


def test_an_entry_held_behind_a_resumed_run_stays_held(repo) -> None:
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1")
    _marker(repo, status="resumed", sizing_rel=SIZING, halted="some_other_halt")
    assert _state(repo, sid) == held.HELD


def test_a_halted_run_does_not_release_a_run_landed_blocker(repo) -> None:
    sid = held.hold(repo, _payload(), [{"kind": "run_landed", "ref": OWNER}], session_id="s1")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _state(repo, sid) == held.HELD


def test_an_owner_does_not_outlive_the_marker_of_a_minted_run_with_no_fire_past_the_grace(tmp_path, monkeypatch) -> None:
    import json
    import time

    from coordinator_core import warp_live
    from coordinator_core.warm import live_runs

    run_id = "warp-2026-12-15-minted-aaaaaa-20261215T000000-aaaaaa"
    stage = tmp_path / "state" / "warp" / run_id
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": "s1"}), encoding="utf-8")
    tokens = tmp_path / ".git" / "coordinator-warp-run-tokens"
    tokens.mkdir(parents=True)
    old = time.time() - warp_live.MINTED_RUNNER_GRACE_SECONDS - 60
    (tokens / f"{run_id}.json").write_text(json.dumps({"run_id": run_id, "minted_at": old}), encoding="utf-8")
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: True)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, rid: False)
    assert held.owner_outlives_marker(tmp_path, run_id) is False
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, rid: True)  # a registered fire holds again
    assert held.owner_outlives_marker(tmp_path, run_id) is True
