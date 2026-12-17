"""Tests for the shared warp-run reader."""

from __future__ import annotations

import json
import subprocess
import time

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

SESSION = "11111111-1111-1111-1111-111111111111"
SIZING = "state/sizings/a.yaml"
WRITES = ("src/a.py", "src/b.py")


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _sizing(repo, rel=SIZING, did: str = "dlv-run-1", status: str = "routed") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'status: {status}  # c\ndeliverable_id: "{did}"  # key\n', encoding="utf-8")


def _run(repo, run_id: str = "r1", writes=WRITES, session=SESSION, sizing_in_submission=SIZING, reconciled: bool = False):
    run_dir = repo / "scratch/warp" / run_id
    run_dir.mkdir(parents=True)
    marker = render_marker(
        CommitRequest(chunks=(ChunkCommit(id="C", title="t", paths=tuple(writes)),), version=1)
    )
    (run_dir / "commit-request.txt").write_text((marker or "") + "\n", encoding="utf-8")
    (run_dir / "submission.json").write_text(
        json.dumps({"session_id": session, "sizing_rel": sizing_in_submission, "submitted_at": 5.5}),
        encoding="utf-8",
    )
    if reconciled:
        (run_dir / "reconciled.json").write_text("{}", encoding="utf-8")
    return run_dir


def _mint(repo, run_id: str = "r1", session=SESSION, sizing=SIZING) -> str:
    return run_token.mint(repo, run_id, "s.mjs", session_id=session, sizing_rel=sizing)


def test_live_run_returns_sizing_deliverable(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo)
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == "dlv-run-1"
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src\\a.py"]) == "dlv-run-1"


def test_no_token_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_other_session_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo, session="22222222-2222-2222-2222-222222222222")
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_raw_ask_token_without_sizing_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo, sizing=None)
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_consumed_token_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo)
    run_token.consume(repo, "r1")
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_expired_token_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo)
    record = run_token._record_path(repo, "r1")
    data = json.loads(record.read_text(encoding="utf-8"))
    data["minted_at"] = time.time() - run_token.TTL_SECONDS - 10
    record.write_text(json.dumps(data), encoding="utf-8")
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_two_distinct_ids_return_empty(repo) -> None:
    _sizing(repo, SIZING, "dlv-one")
    _sizing(repo, "state/sizings/b.yaml", "dlv-two")
    _run(repo, "r1")
    _run(repo, "r2", sizing_in_submission="state/sizings/b.yaml")
    _mint(repo, "r1")
    _mint(repo, "r2", sizing="state/sizings/b.yaml")
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_two_runs_same_id_return_it(repo) -> None:
    _sizing(repo)
    _run(repo, "r1")
    _run(repo, "r2")
    _mint(repo, "r1")
    _mint(repo, "r2")
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == "dlv-run-1"


def test_disjoint_staged_paths_return_empty(repo) -> None:
    _sizing(repo)
    _run(repo)
    _mint(repo)
    assert wrd.live_run_deliverable_id(repo, SESSION, ["other.py"]) == ""
    assert wrd.live_run_deliverable_id(repo, SESSION, []) == ""


def test_reconciled_run_returns_empty(repo) -> None:
    _sizing(repo)
    _run(repo, reconciled=True)
    _mint(repo)
    assert wrd.live_run_deliverable_id(repo, SESSION, ["src/a.py"]) == ""


def test_run_records_reads_submission(repo) -> None:
    _run(repo)
    (rec,) = list(wrd.run_records(repo))
    assert (rec.run_id, rec.session_id, rec.sizing_rel) == ("r1", SESSION, SIZING)
    assert rec.submitted_at == 5.5
    assert rec.writes == WRITES
    assert rec.reconciled is False


def test_run_records_falls_back_to_record_run_json(repo) -> None:
    _run(repo, sizing_in_submission=None)
    rec_dir = repo / "state/warp/r1"
    rec_dir.mkdir(parents=True)
    (rec_dir / "run.json").write_text(json.dumps({"sizing_rel": "state\\sizings\\z.yaml"}), encoding="utf-8")
    (rec,) = list(wrd.run_records(repo))
    assert rec.sizing_rel == "state/sizings/z.yaml"


def test_run_records_reconciled_flag_and_no_marker(repo) -> None:
    run_dir = _run(repo, reconciled=True)
    (run_dir / "commit-request.txt").unlink()
    (rec,) = list(wrd.run_records(repo))
    assert rec.reconciled is True
    assert rec.writes == ()


def test_run_records_empty_without_scratch(repo) -> None:
    assert list(wrd.run_records(repo)) == []


def test_write_reconciled_round_trips(repo) -> None:
    run_dir = _run(repo)
    path = wrd.write_reconciled(run_dir, SIZING, "dlv-run-1", ["abc", "def"])
    assert path.name == wrd.RECONCILED_FILE
    assert json.loads(path.read_text(encoding="utf-8"))["shas"] == ["abc", "def"]
    (rec,) = list(wrd.run_records(repo))
    assert rec.reconciled is True


def test_sizing_scalar_forms(repo) -> None:
    _sizing(repo)
    assert wrd.sizing_scalar(repo, SIZING, "status") == "routed"
    assert wrd.sizing_scalar(repo, SIZING, "deliverable_id") == "dlv-run-1"
    assert wrd.sizing_scalar(repo, SIZING, "missing") == ""
    assert wrd.sizing_scalar(repo, "nope.yaml", "status") == ""


PEER = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.session import touch_record

    dead: set = set()
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: sid not in dead)
    return dead


def _manifest(repo, run_id, writes=(), doc_writes=(), raw=None) -> None:
    d = repo / "state/warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    body = raw if raw is not None else json.dumps({"rows": [{"id": "C1", "writes": list(writes)}], "doc_writes": list(doc_writes)})
    (d / "manifest.json").write_text(body, encoding="utf-8")


def _claims(repo, paths, **kw):
    kw.setdefault("exclude_session", SESSION)
    return wrd.live_run_write_claims(repo, paths, **kw)


def test_claims_manifest_row_path(repo, live) -> None:
    _manifest(repo, "p1", writes=["pkg/op.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["pkg/op.py", "pkg/other.py"]) == {"pkg/op.py": [PEER]}


def test_claims_doc_writes_path(repo, live) -> None:
    _manifest(repo, "p1", doc_writes=["docs/a.md"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["docs\\a.md"]) == {"docs/a.md": [PEER]}


def test_commit_request_prefix_claims_child(repo, live) -> None:
    run_dir = repo / "scratch/warp/p1"
    run_dir.mkdir(parents=True)
    marker = render_marker(
        CommitRequest(chunks=(ChunkCommit(id="C", title="t", prefixes=("pkg/tests/",)),), version=1)
    )
    (run_dir / "commit-request.txt").write_text((marker or "") + "\n", encoding="utf-8")
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["pkg/tests/t.py", "pkg/testsx/t.py"]) == {"pkg/tests/t.py": [PEER]}


def test_peer_prefix_never_holds_a_path_the_asking_run_names_exactly(repo, live) -> None:
    run_dir = repo / "scratch/warp/p1"
    run_dir.mkdir(parents=True)
    marker = render_marker(
        CommitRequest(chunks=(ChunkCommit(id="C", title="t", paths=("pkg/x.py",), prefixes=("pkg/",)),), version=1)
    )
    (run_dir / "commit-request.txt").write_text((marker or "") + "\n", encoding="utf-8")
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    _manifest(repo, "own", writes=["pkg/a.py", "pkg/x.py"])
    got = _claims(repo, ["pkg/a.py", "pkg/x.py", "pkg/b.py"], exclude_run="own")
    assert got == {"pkg/x.py": [PEER], "pkg/b.py": [PEER]}


def test_minted_run_with_unproven_runner_is_not_a_live_peer(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda root, rid, **k: True)
    assert _claims(repo, ["a.py"]) == {}
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}
    monkeypatch.setattr(warp_live, "runner_unproven", lambda root, rid, **k: False)
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}


def test_halted_run_never_reaches_liveness_or_transcript_checks(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live
    from coordinator_core.session import touch_record

    def boom(*a, **k):
        raise AssertionError("liveness probed for a halted run")

    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    monkeypatch.setattr(wrd, "_halted", lambda root, rid, **kwargs: True)
    monkeypatch.setattr(touch_record, "session_live", boom)
    monkeypatch.setattr(warp_live, "runner_unproven", boom)
    assert _claims(repo, ["a.py"]) == {}
    monkeypatch.setattr(wrd, "_halted", lambda root, rid, **kwargs: False)
    monkeypatch.setattr(wrd, "_landed", lambda root, rid: True)
    assert _claims(repo, ["a.py"]) == {}


def test_a_real_minted_run_past_the_grace_with_no_launch_is_not_a_live_peer(repo, live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}
    token = run_token._record_path(repo, "p1")
    record = json.loads(token.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - warp_live.MINTED_RUNNER_GRACE_SECONDS - 60
    token.write_text(json.dumps(record), encoding="utf-8")
    assert _claims(repo, ["a.py"]) == {}


def test_own_session_excluded(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=SESSION)
    assert _claims(repo, ["a.py"]) == {}


def test_ownerless_token_excluded(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs")
    assert _claims(repo, ["a.py"]) == {}


def test_dead_session_excluded(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    live.add(PEER)
    assert _claims(repo, ["a.py"]) == {}


def test_claimed_token_counts(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    token = run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert run_token.redeem(repo, "p1", token, "s.mjs")
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}


def test_expired_token_does_not_count(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + run_token.TTL_SECONDS + 5)
    assert _claims(repo, ["a.py"]) == {}


def test_malformed_manifest_without_commit_request_is_unknown(repo, live) -> None:
    _manifest(repo, "p1", raw="{not json")
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) is None


def test_malformed_manifest_with_commit_request_falls_back(repo, live) -> None:
    _manifest(repo, "p1", raw="{not json")
    _run(repo, run_id="p1", writes=("a.py",))
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}


def test_no_declaration_files_claims_nothing(repo, live) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) == {}


def test_minted_before_keeps_only_senior_runs(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    minted = next(iter(run_token.live_records(repo)))["minted_at"]
    assert _claims(repo, ["a.py"], minted_before=(minted + 1, "z")) == {"a.py": [PEER]}
    assert _claims(repo, ["a.py"], minted_before=(minted, "p1")) == {}
    assert _claims(repo, ["a.py"], minted_before=(minted, "p2")) == {"a.py": [PEER]}


def test_many_runs_many_paths_no_spawn_and_one_listing(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import run as git_run

    monkeypatch.setattr(git_run, "run_git", lambda *a, **k: (_ for _ in ()).throw(AssertionError("git")))
    for i in range(3):
        _manifest(repo, f"p{i}", writes=[f"f{j}.py" for j in range(0, 50, i + 1)])
        run_token.mint(repo, f"p{i}", "s.mjs", session_id=f"{i}" * 8)
    calls = []
    real = run_token.held_records
    monkeypatch.setattr(run_token, "held_records", lambda r: calls.append(1) or real(r))
    out = _claims(repo, [f"f{j}.py" for j in range(50)])
    assert len(calls) == 1
    assert len(out) == 50


def test_exclude_run_skips_record_whatever_its_session(repo, live) -> None:
    _manifest(repo, "p1", writes=["a.py"])
    _manifest(repo, "p2", writes=["b.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    run_token.mint(repo, "p2", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py", "b.py"], exclude_run="p1") == {"b.py": [PEER]}
    assert _claims(repo, ["a.py", "b.py"], exclude_session="", exclude_run="p1") == {"b.py": [PEER]}


def test_exclude_run_skips_malformed_manifest_of_that_run(repo, live) -> None:
    _manifest(repo, "p1", raw="{not json")
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"], exclude_run="p1") == {}


def test_unknown_result_logs_offending_run_id(repo, live, caplog: pytest.LogCaptureFixture) -> None:
    _manifest(repo, "p-bad", raw="{not json")
    run_token.mint(repo, "p-bad", "s.mjs", session_id=PEER)
    with caplog.at_level("WARNING"):
        assert _claims(repo, ["a.py"]) is None
    assert "p-bad" in caplog.text


def test_a_halted_run_declares_nothing(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    halted_run.write_halt_marker(record_dir(repo, "p1"), halted="criterion_not_met", sizing_rel=None)
    assert _claims(repo, ["a.py"]) == {}


def test_a_resumed_run_declares_again(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    halted_run.write_halt_marker(record_dir(repo, "p1"), halted="criterion_not_met", sizing_rel=None)
    halted_run.mark_resumed(record_dir(repo, "p1"))
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}


def test_superseded_run_cannot_claim_commit_request_prefix(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_dir = repo / "scratch/warp/p1"
    run_dir.mkdir(parents=True)
    marker = render_marker(
        CommitRequest(chunks=(ChunkCommit(id="C1", title="bench", prefixes=("pkg/",)),), version=1)
    )
    (run_dir / "commit-request.txt").write_text((marker or "") + "\n", encoding="utf-8")
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["pkg/checker.py"]) == {"pkg/checker.py": [PEER]}
    record = record_dir(repo, "p1")
    halted_run.write_halt_marker(record, halted="criterion_not_met", sizing_rel=None)
    assert halted_run.mark_superseded_by_refire(
        record, prior_engine="old", engine="new", at="2026-11-20T05:00:00Z"
    )
    assert _claims(repo, ["pkg/checker.py"]) == {}


def test_a_landed_run_declares_nothing(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _manifest(repo, "p1", writes=["a.py"])
    _manifest(repo, "p2", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}
    halted_run.write_halt_marker(record_dir(repo, "p1"), halted="criterion_not_met", sizing_rel=None)
    assert halted_run.mark_landed(record_dir(repo, "p1"), "a" * 40)
    assert _claims(repo, ["a.py"]) == {}
    assert wrd.live_record_dir_owners(repo, ["state/warp/p1/x"], exclude_session=SESSION) == {}
    run_token.mint(repo, "p2", "s.mjs", session_id=PEER)
    assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}


def test_withheld_path_is_not_claimed(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import run_withhold

    _manifest(repo, "p1", writes=["a.py", "b.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    run_withhold.record(repo / "state/warp/p1", [{"path": "a.py", "reason": "handed off"}], "t")
    assert _claims(repo, ["a.py", "b.py"]) == {"b.py": [PEER]}


def _owners(repo, paths, **kw):
    """`live_record_dir_owners` as seen from SESSION unless overridden."""
    kw.setdefault("exclude_session", SESSION)
    return wrd.live_record_dir_owners(repo, paths, **kw)


def test_owners_own_run_absent(repo, live) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=SESSION)
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}


def test_owners_live_peer_run_present(repo, live) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    got = _owners(repo, ["state/warp/p1/run.json", "state\\warp\\p1\\sub\\x.json", "state/warp/p2/run.json"])
    assert got == {"state/warp/p1/run.json": [PEER], "state/warp/p1/sub/x.json": [PEER]}


def test_owners_dead_peer_absent(repo, live) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    live.add(PEER)
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}


def test_owners_expired_token_absent(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + run_token.TTL_SECONDS + 5)
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}


def test_owners_halted_run_absent(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    halted_run.write_halt_marker(record_dir(repo, "p1"), halted="criterion_not_met", sizing_rel=None)
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}


def test_owners_unheld_run_and_outside_paths_absent(repo, live) -> None:
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert _owners(repo, ["state/warp/p9/run.json", "src/a.py", "state/warp", "state/warp/"]) == {}


def test_owners_claimed_fresh_present_expired_absent(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    token = run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    assert run_token.redeem(repo, "p1", token, "s.mjs")
    assert _owners(repo, ["state/warp/p1/run.json"]) == {"state/warp/p1/run.json": [PEER]}
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + run_token.TTL_SECONDS + 5)
    assert _owners(repo, ["state/warp/p1/run.json"]) == {}


def test_run_records_reads_other_box_run_from_tracked_outcome(tmp_path: Path) -> None:
    import json as _json
    from coordinator_core.ops import warp_run_deliverable as wrd

    ev = tmp_path / "state" / "run-evidence"
    for name, state in (("ask-landed-1", "landed"), ("ask-halted-1", "halted")):
        (ev / name).mkdir(parents=True)
        (ev / name / "outcome.json").write_text(
            _json.dumps({"run_id": name, "state": state, "sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8"
        )
    recs = {r.run_id: r for r in wrd.run_records(tmp_path)}
    assert recs["ask-landed-1"].reconciled is True
    assert recs["ask-halted-1"].reconciled is False
    assert recs["ask-halted-1"].sizing_rel == "state/sizings/s.yaml"


def test_claims_inside_a_land_scope_share_one_peer_view_and_match_outside_a_scope(repo, live, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    for n in range(3):
        _manifest(repo, f"p{n}", writes=[f"pkg/m{n}.py"])
        run_token.mint(repo, f"p{n}", "s.mjs", session_id=PEER)
    paths = ["pkg/m0.py", "pkg/m1.py", "pkg/m2.py", "pkg/none.py"]
    expected = _claims(repo, paths)
    assert set(expected) == {"pkg/m0.py", "pkg/m1.py", "pkg/m2.py"}

    listed: list = []
    decided: list = []
    real_held, real_live = run_token.held_records, wrd._live_peer_run
    monkeypatch.setattr(run_token, "held_records", lambda root: listed.append(1) or real_held(root))
    monkeypatch.setattr(
        wrd, "_live_peer_run", lambda root, record, *a, **k: decided.append(record["run_id"]) or real_live(root, record, *a, **k)
    )
    with land_deadline.scope(60.0):
        assert _claims(repo, paths) == expected
        assert _claims(repo, ["pkg/m1.py"]) == {"pkg/m1.py": [PEER]}
    assert len(listed) == 1
    assert sorted(decided) == ["p0", "p1", "p2"]

    listed.clear()
    decided.clear()
    assert _claims(repo, paths) == expected
    assert _claims(repo, paths) == expected
    assert len(listed) == 2 and len(decided) == 6


def test_a_land_scope_peer_view_is_never_held_into_a_following_scope(repo, live) -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    _manifest(repo, "p1", writes=["a.py"])
    run_token.mint(repo, "p1", "s.mjs", session_id=PEER)
    with land_deadline.scope(60.0):
        assert _claims(repo, ["a.py"]) == {"a.py": [PEER]}
    live.add(PEER)
    with land_deadline.scope(60.0):
        assert _claims(repo, ["a.py"]) == {}


ASK = "ask-20261127T140010-df8872"
RESEARCH = "pipeline-research-20261127T140320-b93a37"
CHAIN_SIZING = "state/sizings/2026-11/chained.yaml"


def _chained_ask(repo: Path, now: float, child_age: float, child_record: bool = False) -> None:
    import os
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    old = now - 3 * wrd.MINTED_STALE_SECONDS
    ask_dir = record_dir(repo, ASK)
    ask_dir.mkdir(parents=True)
    (ask_dir / "run.json").write_text(json.dumps({"sizing_rel": CHAIN_SIZING}), encoding="utf-8")
    write_run_stage_at(ask_dir, "minted", now=datetime.fromtimestamp(old, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    for entry in [*ask_dir.iterdir(), ask_dir]:
        os.utime(entry, (old, old))
    scratch = repo / "scratch/warp"
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / f"{RESEARCH}.workflow.mjs.emitted.json").write_text(
        json.dumps({"sizing": CHAIN_SIZING}), encoding="utf-8",
    )
    child = scratch / RESEARCH
    (child / "stages").mkdir(parents=True)
    (child / "stages" / "s1.json").write_text("{}", encoding="utf-8")
    when = now - child_age
    for entry in [child / "stages" / "s1.json", child / "stages", child]:
        os.utime(entry, (when, when))
    if child_record:
        rdir = record_dir(repo, RESEARCH)
        rdir.mkdir(parents=True)
        (rdir / "halted.json").write_text(json.dumps({"status": "halted", "halted": "commit"}), encoding="utf-8")
        os.utime(rdir, (old, old))


def test_minted_ask_with_active_chained_research_child_is_not_stale(repo) -> None:
    now = time.time()
    _chained_ask(repo, now, child_age=60)
    assert wrd._stale_at_minted(repo, ASK, now) is False


def test_minted_ask_with_idle_chained_research_child_is_stale(repo) -> None:
    now = time.time()
    _chained_ask(repo, now, child_age=2 * wrd.MINTED_STALE_SECONDS)
    assert wrd._stale_at_minted(repo, ASK, now) is True


def test_minted_ask_with_halted_chained_research_child_is_stale(repo) -> None:
    now = time.time()
    _chained_ask(repo, now, child_age=60, child_record=True)
    assert wrd._stale_at_minted(repo, ASK, now) is True


def test_minted_ask_whose_research_child_names_another_sizing_is_stale(repo) -> None:
    now = time.time()
    _chained_ask(repo, now, child_age=60)
    receipt = repo / "scratch/warp" / f"{RESEARCH}.workflow.mjs.emitted.json"
    receipt.write_text(json.dumps({"sizing": "state/sizings/other.yaml"}), encoding="utf-8")
    assert wrd._stale_at_minted(repo, ASK, now) is True


RESTART_RUN = "warp-2026-12-01-b17ac2-20261201T140923-d5315c"


def _d5315c_records(repo: Path, now: float, script: bool = True, launch: bool = True) -> Path:
    import os
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    old = now - 3 * wrd.MINTED_STALE_SECONDS
    rdir = record_dir(repo, RESTART_RUN)
    rdir.mkdir(parents=True)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": CHAIN_SIZING}), encoding="utf-8")
    write_run_stage_at(rdir, "minted", now=datetime.fromtimestamp(old, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    script_rel = f"state/warp/{RESTART_RUN}/resume-script.workflow.mjs"
    if script:
        (rdir / "resume-script.workflow.mjs").write_text("// stored\n", encoding="utf-8")
    if launch:
        (rdir / "refire-launches.jsonl").write_text(
            json.dumps({"script_path": script_rel, "script_sha256": "0" * 64, "kind": "stored", "launched_at": old}) + "\n",
            encoding="utf-8",
        )
    for entry in [*rdir.iterdir(), rdir]:
        os.utime(entry, (old, old))
    return rdir


def test_restart_minted_refire_with_a_stored_launch_is_kept(repo) -> None:
    now = time.time()
    rdir = _d5315c_records(repo, now)
    assert wrd._stale_at_minted(repo, RESTART_RUN, now) is False
    assert not (rdir / "halted.json").exists()


def test_restart_minted_run_with_no_launch_record_is_still_abandoned(repo) -> None:
    now = time.time()
    _d5315c_records(repo, now, launch=False)
    assert wrd._stale_at_minted(repo, RESTART_RUN, now) is True


def test_restart_minted_launch_whose_script_is_gone_is_still_abandoned(repo) -> None:
    now = time.time()
    _d5315c_records(repo, now, script=False)
    assert wrd._stale_at_minted(repo, RESTART_RUN, now) is True


def test_restart_minted_refire_is_still_bounded_by_the_wall_timeout(repo) -> None:
    now = time.time()
    _d5315c_records(repo, now)
    assert wrd._stale_at_minted(repo, RESTART_RUN, now) is False
    assert wrd._past_wall_timeout(repo, RESTART_RUN, now + wrd.RUN_WALL_TIMEOUT_SECONDS) is not None


def _ledger_halted_run(repo: Path, run_id: str, parent: str = "", remaining: str = "R1 still open") -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    run = {"sizing_rel": SIZING}
    if parent:
        run["resumed_from"] = parent
    (rdir / "run.json").write_text(json.dumps(run), encoding="utf-8")
    (rdir / "halted.json").write_text(
        json.dumps({
            "halted": "ledger-check", "sizing_rel": SIZING, "blocking": ["R1"],
            "blocking_items": [{"id": "R1", "remaining": [remaining], "evidence": ""}],
        }),
        encoding="utf-8",
    )
    (rdir / "manifest.json").write_text(json.dumps({"rows": [], "owed": [], "gated": []}), encoding="utf-8")
    write_run_stage_at(rdir, "minted", now="2026-01-01T00:00:00Z", session_id="s1")
    return rdir


def _abandoned_child(repo: Path, remaining_child: str) -> tuple:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (repo / ".git").mkdir(exist_ok=True)
    _ledger_halted_run(repo, "run-a")
    _ledger_halted_run(repo, "run-b", parent="run-a", remaining=remaining_child)
    rdir = record_dir(repo, "run-c")
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps({"sizing_rel": SIZING, "resumed_from": "run-b"}), encoding="utf-8")
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    write_run_stage_at(rdir, "minted", now="2026-01-01T00:00:00Z", session_id="s1")
    return rdir, "run-c"


def _spooled_count(repo: Path) -> int:
    from coordinator_core.ask_spool import record

    return len(record.list_pending(str(repo)))


def test_abandon_after_a_same_reason_lineage_spools_nothing_and_names_the_exit(repo) -> None:
    rdir, run_id = _abandoned_child(repo, "R1 still open")
    wrd._halt_abandoned(repo, run_id)
    marker = json.loads((rdir / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == wrd.ABANDONED_AT_MINTED
    assert marker["next_action"]["kind"] == "exit"
    assert marker["next_action"]["route"] == "revise"
    assert "run-a" in marker["next_action"]["reason"]
    assert _spooled_count(repo) == 0
    assert not (rdir / wrd.ABANDON_RETRY_FILE).exists()


def test_abandon_after_differing_halts_still_refires_once(repo) -> None:
    rdir, run_id = _abandoned_child(repo, "R1 changed line")
    wrd._halt_abandoned(repo, run_id)
    marker = json.loads((rdir / "halted.json").read_text(encoding="utf-8"))
    assert marker["next_action"]["kind"] == "refire"
    assert _spooled_count(repo) == 1


def test_one_sweep_lists_each_directory_once_and_a_bare_call_lists_every_time(tmp_path, monkeypatch) -> None:
    for name in ("a", "b"):
        (tmp_path / name / "run-1").mkdir(parents=True)
    listed: list[str] = []
    real = wrd.os.scandir

    def counting(path):
        listed.append(str(path))
        return real(path)

    monkeypatch.setattr(wrd.os, "scandir", counting)
    now = time.time()
    with wrd.one_listing_per_sweep():
        for _ in range(4):
            assert wrd._recent_dir_names(tmp_path / "a", now, 600.0) == {"run-1"}
            assert wrd._recent_dir_names(tmp_path / "b", now, 600.0) == {"run-1"}
        assert wrd._recent_dir_names(tmp_path / "a", now + 10_000, 600.0) == set()
    assert sorted(listed) == [str(tmp_path / "a"), str(tmp_path / "b")]
    listed.clear()
    for _ in range(3):
        wrd._recent_dir_names(tmp_path / "a", now, 600.0)
    assert len(listed) == 3  # outside the block nothing is cached
