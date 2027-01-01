"""run_record_set: the run dir's and the run's declared record writes that are untracked or dirty."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.install.runtime_ignore_apply import STATE_WARP_BLOCK_RULES
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run, run_record_check, run_record_set as rrs
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.state_commit_policy import STATE_BLOB_MAX_BYTES
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "ask-20261128T000000-aaaaaa"
RUN_DIR = f"{RECORD_DIR_ROOT}/{RUN}"
TRACKED_RECORD = "docs/wiki/note.md"
CLEAN_RECORD = "docs/wiki/clean.md"
NEW_RECORD = "state/run-evidence/e1.md"
UNPRINTED_RECORD = "state/run-evidence/e2.md"
IGNORED_RECORD = "state/cache/c1.md"
HELD_RECORD = "docs/wiki/held.md"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\nstate/cache/\n")
    _write(root, TRACKED_RECORD, "seed\n")
    _write(root, CLEAN_RECORD, "seed\n")
    _write(root, HELD_RECORD, "seed\n")
    _write(root, f"{RUN_DIR}/run.json", "{}\n")
    _git(root, "add", "-f", ".")
    _git(root, "commit", "-q", "-m", "seed")
    declared = [TRACKED_RECORD, CLEAN_RECORD, NEW_RECORD, UNPRINTED_RECORD, IGNORED_RECORD, HELD_RECORD, "scratch/x.md"]
    _write(root, f"{RUN_DIR}/manifest.json", json.dumps({"review_declared_paths": declared}))
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


def _dirty_the_run(root: Path) -> None:
    _write(root, TRACKED_RECORD, "edited by the run\n")
    _write(root, NEW_RECORD, "new\n")
    _write(root, UNPRINTED_RECORD, "unprinted\n")
    _write(root, IGNORED_RECORD, "ignored\n")
    _write(root, f"{RUN_DIR}/prompts/p1.md", "p\n")
    prints = {NEW_RECORD: blob_sha(b"new\n"), TRACKED_RECORD: blob_sha(b"edited by the run\n")}
    _write(root, f"{RUN_DIR}/write_prints.json", json.dumps(prints))
    _write(root, f"{RUN_DIR}/halted.json", "{}\n")


def test_the_run_dir_and_declared_records_split_into_untracked_dirty_and_withheld(repo) -> None:
    _dirty_the_run(repo)

    got = rrs.run_record_set(repo, RUN)

    assert set(got.untracked) == {f"{RUN_DIR}/halted.json", f"{RUN_DIR}/manifest.json", NEW_RECORD}
    assert got.dirty_tracked == (TRACKED_RECORD,)
    assert got.withheld == (UNPRINTED_RECORD,)
    assert got.product == ()


def test_a_clean_tracked_record_an_ignored_path_and_a_scratch_path_are_named_nowhere(repo) -> None:
    _dirty_the_run(repo)
    _write(repo, "scratch/x.md", "s\n")

    got = rrs.run_record_set(repo, RUN)

    named = {*got.untracked, *got.dirty_tracked, *got.withheld, *got.product}
    assert not named & {CLEAN_RECORD, IGNORED_RECORD, "scratch/x.md", f"{RUN_DIR}/run.json"}


def test_a_peer_held_record_is_dropped_from_every_field(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    _write(repo, HELD_RECORD, "peer edit\n")
    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: {HELD_RECORD: ["peer-session"]})

    got = rrs.run_record_set(repo, RUN)

    assert HELD_RECORD not in {*got.untracked, *got.dirty_tracked, *got.withheld, *got.product}
    assert TRACKED_RECORD in got.dirty_tracked


def test_plan_row_product_paths_are_kept_apart_from_the_record_members(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    _write(repo, "pkg/mod.py", "x = 1\n")
    monkeypatch.setattr(rrs, "_plan_row_writes", lambda *a, **k: (["pkg/mod.py"], ["docs/delivery/em.md"]))

    got = rrs.run_record_set(repo, RUN)

    assert got.product == ("pkg/mod.py", "docs/delivery/em.md")
    assert not {"pkg/mod.py", "docs/delivery/em.md"} & {*got.untracked, *got.dirty_tracked, *got.withheld}


def test_a_product_path_a_peer_holds_is_not_reported_as_product(repo, monkeypatch) -> None:
    _write(repo, "pkg/mod.py", "x = 1\n")
    monkeypatch.setattr(rrs, "_plan_row_writes", lambda *a, **k: (["pkg/mod.py"], []))
    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: {"pkg/mod.py": ["peer-session"]})
    _write(repo, f"{RUN_DIR}/manifest.json", json.dumps({"review_declared_paths": ["pkg/mod.py"]}))

    assert rrs.run_record_set(repo, RUN).product == ()


def test_a_clean_run_spawns_no_git_and_reports_nothing(repo, monkeypatch) -> None:
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "all")

    def no_spawn(*a, **k):
        raise AssertionError("check-ignore spawned for a run with nothing untracked")

    monkeypatch.setattr(rrs, "_check_ignore", no_spawn)

    got = rrs.run_record_set(repo, RUN)

    assert got.untracked == () and got.dirty_tracked == () and got.withheld == ()


def test_an_injected_ignore_scan_replaces_the_check_ignore_spawn(repo, monkeypatch) -> None:
    _dirty_the_run(repo)

    def no_spawn(*a, **k):
        raise AssertionError("check-ignore spawned despite an injected scan")

    monkeypatch.setattr(rrs, "_check_ignore", no_spawn)
    seen: list = []

    def scan(paths: list) -> list:
        seen.append(list(paths))
        return [p for p in paths if p == NEW_RECORD]

    got = rrs.run_record_set(repo, RUN, ignored_among=scan)

    assert len(seen) == 1 and NEW_RECORD in seen[0]
    assert NEW_RECORD not in got.untracked


def test_a_run_with_no_manifest_still_reports_its_run_dir(repo) -> None:
    (repo / RUN_DIR / "manifest.json").unlink()
    _write(repo, f"{RUN_DIR}/halted.json", "{}\n")

    got = rrs.run_record_set(repo, RUN)

    assert got.untracked == (f"{RUN_DIR}/halted.json",)


def test_an_unsafe_run_id_raises(repo) -> None:
    with pytest.raises(ValueError):
        rrs.run_record_set(repo, "../x")


def _declare(root: Path, paths: list) -> None:
    _write(root, f"{RUN_DIR}/manifest.json", json.dumps({"review_declared_paths": paths}))


def test_an_uncredited_source_file_in_the_declared_paths_and_the_footprint_is_product(repo) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import LEG_FOOTPRINT_FILE

    _declare(repo, ["pkg/declared.py", NEW_RECORD])
    _write(repo, f"{RUN_DIR}/{LEG_FOOTPRINT_FILE}", json.dumps({"writes": ["pkg/footprint.py"]}))
    for rel in ("pkg/declared.py", "pkg/footprint.py"):
        _write(repo, rel, "x = 1\n")
    _write(repo, NEW_RECORD, "new\n")
    _write(repo, f"{RUN_DIR}/write_prints.json", json.dumps({NEW_RECORD: blob_sha(b"new\n")}))

    got = rrs.run_record_set(repo, RUN)

    assert set(got.product) == {"pkg/declared.py", "pkg/footprint.py"}
    assert NEW_RECORD in got.untracked
    assert not {"pkg/declared.py", "pkg/footprint.py"} & {*got.untracked, *got.dirty_tracked, *got.withheld}


def test_a_withheld_key_is_no_record_member(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.run_withhold.read", lambda dirs: {NEW_RECORD: "ruled out"})

    got = rrs.run_record_set(repo, RUN)

    assert NEW_RECORD not in {*got.untracked, *got.withheld}
    assert NEW_RECORD in got.product
    assert got.dirty_tracked == (TRACKED_RECORD,)


@pytest.mark.parametrize(
    ("reason", "is_record"), [("halt-record-only", True), ("a peer holds it", False)], ids=["halt_record_only", "other_reason"]
)
def test_a_halted_withheld_key_is_a_record_only_for_the_halt_record_only_reason(repo, monkeypatch, reason, is_record) -> None:
    _dirty_the_run(repo)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_run.halted_withheld", lambda base: {NEW_RECORD: reason})

    got = rrs.run_record_set(repo, RUN)

    assert (NEW_RECORD in got.untracked) is is_record
    assert (NEW_RECORD in got.product) is (not is_record)


def test_a_docs_path_a_commit_request_chunk_declares_is_product(repo) -> None:
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    marker_rel = "scratch/warp/marker.txt"
    marker = render_marker(CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("docs/wiki/guide.md",)),)))
    _write(repo, marker_rel, marker + "\n")
    _write(repo, f"{RUN_DIR}/manifest.json", json.dumps({"marker_path": marker_rel, "review_declared_paths": ["docs/wiki/guide.md", NEW_RECORD]}))
    _write(repo, "docs/wiki/guide.md", "guide\n")
    _write(repo, NEW_RECORD, "new\n")
    _write(repo, f"{RUN_DIR}/write_prints.json", json.dumps({NEW_RECORD: blob_sha(b"new\n")}))

    got = rrs.run_record_set(repo, RUN)

    assert "docs/wiki/guide.md" in got.product
    assert "docs/wiki/guide.md" not in {*got.untracked, *got.withheld}
    assert NEW_RECORD in got.untracked


def test_a_run_dir_past_its_file_cap_reports_incomplete_coverage(repo, monkeypatch) -> None:
    monkeypatch.setattr(rrs, "RUN_DIR_MAX_FILES", 2)
    for i in range(4):
        _write(repo, f"{RUN_DIR}/prompts/p{i}.md", "p\n")

    got = rrs.run_record_set(repo, RUN)

    assert got.incomplete is True
    assert len(got.untracked) <= 2


def test_a_complete_listing_is_not_flagged_incomplete(repo) -> None:
    _dirty_the_run(repo)

    assert rrs.run_record_set(repo, RUN).incomplete is False


SIZING = "state/sizings/2026-11/s.yaml"
PLAN = "docs/plans/2026-11/p.md"


def _record_graph(root: Path) -> None:
    _write(root, f"{RUN_DIR}/run.json", json.dumps({"sizing_rel": SIZING}))
    _write(root, SIZING, f"plan: {PLAN}\n")
    _write(root, PLAN, f"---\nsizing_object: {SIZING}\n---\n")


def test_the_unprinted_sizing_plan_and_outcome_are_admitted_and_other_unprinted_paths_are_not(repo) -> None:
    _record_graph(repo)
    _write(repo, UNPRINTED_RECORD, "unprinted\n")
    outcome = f"state/run-evidence/{RUN}/outcome.json"
    _write(repo, outcome, "{}\n")

    got = rrs.run_record_set(repo, RUN)

    assert {SIZING, PLAN, outcome} <= set(got.untracked)
    assert got.withheld == (UNPRINTED_RECORD,)


def test_a_peer_held_sizing_is_not_admitted(repo, monkeypatch) -> None:
    _record_graph(repo)
    monkeypatch.setattr(land_run, "_peer_held", lambda *a, **k: {SIZING: ["peer-session"]})

    got = rrs.run_record_set(repo, RUN)

    assert SIZING not in {*got.untracked, *got.dirty_tracked}
    assert PLAN in got.untracked


def test_an_oversize_record_is_left_out_named_and_hidden_and_the_rest_commits(repo, monkeypatch) -> None:
    big = f"{RUN_DIR}/returns.json"
    _write(repo, big, "x" * (STATE_BLOB_MAX_BYTES + 1))
    _write(repo, f"{RUN_DIR}/halted.json", "{}\n")
    seen = _capture_commit(monkeypatch, {"committed": True, "sha": "abc123"})

    out = rrs.commit_run_record(repo, repo, RUN)

    assert out["oversize"] == [big]
    assert big not in seen[0]["paths"] and f"{RUN_DIR}/halted.json" in seen[0]["paths"]
    assert big not in _git(repo, "status", "--porcelain", "-uall")


@pytest.mark.foreign_repo
def test_a_repo_hosting_no_coordinator_state_gets_no_record_commit(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    seen = _capture_commit(monkeypatch, {"committed": True, "sha": "abc123"})

    assert rrs.commit_run_record(repo, repo, RUN) == {} and seen == []


def _end_and_check(root: Path) -> None:
    """Commit the run's record for real under the shipped ignore block, then run the per-run check."""
    _write(root, ".gitignore", "\n".join(["scratch/", ".coordinator-local/", *STATE_WARP_BLOCK_RULES]) + "\n")
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-q", "-m", "ignore block")
    out = rrs.commit_run_record(root, root, RUN)
    assert out.get("sha"), out
    assert run_record_check.main(["--repo", str(root), "--run", RUN]) == 0


@pytest.mark.parametrize("end", ["landed", "halted", "abandoned", "no-sizing"])
def test_the_record_check_passes_after_each_kind_of_run_end(repo, end) -> None:
    from coordinator_core.ops.dispatch_emit.run_artifacts import write_tracked_outcome

    (repo / RUN_DIR / "manifest.json").unlink()
    _write(repo, f"{RUN_DIR}/ask.md", "ask\n")
    _write(repo, f"{RUN_DIR}/prompts/p.md", "scratch\n")
    if end != "no-sizing":
        _record_graph(repo)
    if end in ("halted", "abandoned"):
        _write(repo, f"{RUN_DIR}/halted.json", json.dumps({"status": "halted"}))
    assert write_tracked_outcome(repo, RUN, "landed" if end == "no-sizing" else end)

    _end_and_check(repo)

    assert f"{RUN_DIR}/ask.md" in _git(repo, "ls-files").split()


def _capture_commit(monkeypatch, reply: dict) -> list:
    seen: list = []

    def fake(worktree_root, repo_root, params):
        seen.append(params)
        return reply

    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_record_commit._commit_v2_retrying_ref_cas", fake)
    return seen


def test_commit_run_record_names_the_untracked_and_own_dirty_members_in_one_commit(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    seen = _capture_commit(monkeypatch, {"committed": True, "sha": "abc123"})
    monkeypatch.setattr("coordinator_core.git.checkpoint_hunks.checkpoint_own_blobs", lambda *a, **k: ({TRACKED_RECORD: "b" * 40}, []))

    out = rrs.commit_run_record(repo, repo, RUN)

    assert len(seen) == 1
    assert set(seen[0]["paths"]) == {*rrs.run_record_set(repo, RUN).untracked, TRACKED_RECORD}
    assert seen[0]["supplied_blobs"] == {TRACKED_RECORD: "b" * 40}
    assert UNPRINTED_RECORD not in seen[0]["paths"]
    assert out["sha"] == "abc123" and set(out["paths"]) == set(seen[0]["paths"])


def test_commit_run_record_leaves_a_peer_held_dirty_path_out_and_names_it(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    seen = _capture_commit(monkeypatch, {"committed": True, "sha": "abc123"})
    monkeypatch.setattr("coordinator_core.git.checkpoint_hunks.checkpoint_own_blobs", lambda *a, **k: ({}, [TRACKED_RECORD]))

    out = rrs.commit_run_record(repo, repo, RUN)

    assert TRACKED_RECORD not in seen[0]["paths"]
    assert out["withheld"] == [TRACKED_RECORD]


def test_commit_run_record_returns_nothing_when_nothing_is_owed(repo, monkeypatch) -> None:
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "all")
    seen = _capture_commit(monkeypatch, {"committed": True, "sha": "abc123"})

    assert rrs.commit_run_record(repo, repo, RUN) == {} and seen == []


def test_commit_run_record_turns_a_failed_commit_into_an_error_and_never_raises(repo, monkeypatch) -> None:
    _dirty_the_run(repo)
    _capture_commit(monkeypatch, {"committed": False, "error": "ref lost"})
    monkeypatch.setattr("coordinator_core.git.checkpoint_hunks.checkpoint_own_blobs", lambda *a, **k: ({}, []))

    out = rrs.commit_run_record(repo, repo, RUN)

    assert out["error"] == "ref lost" and "sha" not in out

    def boom(*a, **k):
        raise RuntimeError("index unreadable")

    monkeypatch.setattr(rrs, "run_record_set", boom)
    assert "index unreadable" in rrs.commit_run_record(repo, repo, RUN)["error"]
