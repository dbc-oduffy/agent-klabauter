"""abandoned_runs: the pure predicate and message, and the reaper op over a tmp repo."""

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs as ar
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.testing import git_setup
from coordinator_core.testing.git_write import write_seen_by_git
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ROOT = "state/warp"
NOW = 1_000_000_000.0
OLD = NOW - run_token.TTL_SECONDS - 10


def test_op_name_and_kind():
    assert ar.OP_NAME == "dispatch.reap_abandoned_runs"
    assert ar.HALTED_KIND == "abandoned"


def test_stale_unlive_run_is_abandoned_sorted():
    changed = {f"{ROOT}/b/manifest.json", f"{ROOT}/a/x.json"}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": OLD, "b": OLD}, NOW) == ["a", "b"]


def test_live_run_excluded():
    changed = {f"{ROOT}/a/x.json", f"{ROOT}/b/x.json"}
    assert ar.abandoned_run_ids(changed, {"a"}, ROOT, {"a": OLD, "b": OLD}, NOW) == ["b"]


def test_nested_path_ignored():
    assert ar.abandoned_run_ids({f"{ROOT}/a/sub/x.json"}, set(), ROOT, {"a": OLD}, NOW) == []


def test_path_outside_record_root_ignored():
    changed = {"state/sizings/a/x.json", f"{ROOT}x/a/x.json", "other/state/warp/a/x.json"}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": OLD}, NOW) == []


def test_young_run_not_abandoned():
    young = NOW - ar.TOKENLESS_QUIET_SECONDS + 10
    assert ar.abandoned_run_ids({f"{ROOT}/a/x.json"}, set(), ROOT, {"a": young}, NOW) == []


def test_past_wall_run_reaped_despite_fresh_mtime_and_live_excludes_it():
    young = NOW - 5
    changed = {f"{ROOT}/a/x.json", f"{ROOT}/b/x.json"}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": young, "b": young}, NOW, past_wall={"a"}) == ["a"]
    assert ar.abandoned_run_ids(changed, {"a"}, ROOT, {"a": young, "b": young}, NOW, past_wall={"a"}) == []


def test_missing_mtime_not_abandoned():
    assert ar.abandoned_run_ids({f"{ROOT}/a/x.json"}, set(), ROOT, {}, NOW) == []


def test_empty_input():
    assert ar.abandoned_run_ids(set(), set(), ROOT, {}, NOW) == []


def test_message_carries_halted_by_abandoned():
    msg = ar.reap_message(["a", "b"])
    assert "Halted-By: abandoned" in msg
    assert "a, b" in msg.splitlines()[0]


QUIET_OLD = NOW - ar.QUIET_SECONDS - 10
QUIET_YOUNG = NOW - ar.QUIET_SECONDS + 10


def test_superseded_run_ended_inside_ttl_after_quiet_floor():
    changed = {f"{ROOT}/a/x.json", f"{ROOT}/b/x.json"}
    mt = {"a": QUIET_OLD, "b": QUIET_YOUNG}
    assert ar.abandoned_run_ids(changed, set(), ROOT, mt, NOW, later_stamp_of={"a": "z", "b": "z"}) == ["a"]


def test_halt_marked_run_ended_after_quiet_floor():
    changed = {f"{ROOT}/a/x.json"}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_OLD}, NOW, halted={"a"}) == ["a"]
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_YOUNG}, NOW, halted={"a"}) == []


def test_late_written_run_ended_after_quiet_floor():
    changed = {f"{ROOT}/a/x.json"}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_OLD}, NOW, late_written={"a"}) == ["a"]


def test_tokenless_run_ended_only_after_tokenless_quiet_floor():
    changed = {f"{ROOT}/a/x.json"}
    old = NOW - ar.TOKENLESS_QUIET_SECONDS - 10
    young = NOW - ar.TOKENLESS_QUIET_SECONDS + 10
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_OLD}, NOW) == []
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": young}, NOW) == []
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": old}, NOW) == ["a"]
    assert ar.abandoned_run_ids(changed, {"a"}, ROOT, {"a": old}, NOW) == []


def test_live_run_stays_even_when_superseded_halted_and_late():
    out = ar.abandoned_run_ids(
        {f"{ROOT}/a/x.json"}, {"a"}, ROOT, {"a": QUIET_OLD}, NOW,
        later_stamp_of={"a": "z"}, halted={"a"}, late_written={"a"},
    )
    assert out == []


# --- the op over a tmp repo -------------------------------------------------------------

LIMIT_WITH_CANDIDATES = 2

STALE = "ask-20261001T000000-aaaaaa"
STALE2 = "ask-20261001T000001-bbbbbb"
LIVE = "ask-20261001T000002-cccccc"
CLAIMED = "ask-20261001T000003-dddddd"
YOUNG = "ask-20261001T000004-eeeeee"
SCRIPT = "run.mjs"
SIZING = "state/sizings/orphan.yaml"
HELD_SIZING = "state/sizings/held.yaml"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _kept(run_id: str, *names: str) -> set[str]:
    return {f"{ROOT}/{run_id}/{n}" for n in names}


def _record(root: Path, run_id: str, *, age: float, sizing: str | None = None) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "ask.md").write_text("ask\n", encoding="utf-8")
    (rec / "run.json").write_text(json.dumps({"sizing_rel": sizing} if sizing else {}), encoding="utf-8")
    stamp = time.time() - age
    for f in rec.iterdir():
        os.utime(f, (stamp, stamp))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / "state" / "sizings").mkdir(parents=True)
    for rel in (SIZING, HELD_SIZING):
        (root / rel).write_text("a: 1\n", encoding="utf-8")
    old = run_token.TTL_SECONDS + 3600
    _record(root, STALE, age=old, sizing=SIZING)
    _record(root, STALE2, age=old)
    _record(root, LIVE, age=old, sizing=HELD_SIZING)
    _record(root, CLAIMED, age=old)
    _record(root, YOUNG, age=60)
    run_token.mint(root, LIVE, SCRIPT, session_id="s", sizing_rel=HELD_SIZING)
    token = run_token.mint(root, CLAIMED, SCRIPT)
    assert run_token.redeem(root, CLAIMED, token, SCRIPT)
    return root


def _porcelain(root: Path) -> set[str]:
    return {l[3:] for l in _git(["status", "--porcelain", "-uall"], root).splitlines()}


def _reap(root: Path, **params) -> dict:
    return ar._handler(params, repo_root=root / ".git")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_reaper_lands_abandoned_runs_and_orphaned_sizing_in_one_commit(repo):
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _reap(repo)

    assert out["ok"] is True
    assert out["reaped"] == [STALE, STALE2]
    assert out["sizings"] == [SIZING]
    assert _git(["rev-parse", "HEAD~1"], repo).strip() == head
    names = set(_git(["show", "--name-only", "--format=", "HEAD"], repo).split())
    assert names == {f"state/run-evidence/2026-10/{r}/outcome.json" for r in (STALE, STALE2)} | {SIZING} | _kept(
        STALE, "ask.md", "run.json", "halted.json"
    ) | _kept(STALE2, "ask.md", "run.json", "halted.json")
    assert "Halted-By: abandoned" in _git(["log", "-1", "--format=%B"], repo)
    assert out["committed_sha"] == _git(["rev-parse", "HEAD"], repo).strip()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_live_claimed_and_young_runs_stay_dirty(repo):
    _reap(repo)

    dirty = _porcelain(repo)
    for run_id in (LIVE, CLAIMED, YOUNG):
        assert f"state/warp/{run_id}/ask.md" in dirty
    assert HELD_SIZING in dirty
    assert not any((STALE in p or STALE2 in p) and not p.startswith(("state/warp/", ".coordinator-local/")) for p in dirty)
    assert SIZING not in dirty


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_second_call_is_a_noop(repo):
    _reap(repo)
    (repo / ".gitignore").write_text("state/warp/\n", encoding="utf-8")
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _reap(repo)

    assert out["reaped"] == [] and out["committed_sha"] is None
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dry_run_commits_nothing(repo):
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _reap(repo, dry_run=True)

    assert out["reaped"] == [STALE, STALE2] and out["committed_sha"] is None
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


MID_AGE = ar.QUIET_SECONDS + 300
DEAD_AGE = ar.TOKENLESS_QUIET_SECONDS + 600
assert MID_AGE < run_token.TTL_SECONDS

FOO_SIZING = "state/sizings/foo.yaml"
FOO_BATON = "state/handoffs/foo-baton.md"
FOO_PLAN = "docs/plans/foo.md"
FOO_EVIDENCE = "docs/plans/foo.evidence.yaml"
FOO_OLD = "warp-foo-20261001T000000-aaaaaa"
FOO_NEW = "warp-foo-20261001T000100-bbbbbb"


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _foo_graph(root: Path) -> None:
    _write(root, FOO_SIZING, f"baton: {FOO_BATON}\nplan: {FOO_PLAN}\n")
    _write(root, FOO_BATON, "---\ncarried_items: []\n---\nbaton\n")
    for rel in (FOO_PLAN, FOO_EVIDENCE):
        _write(root, rel)


@pytest.fixture
def bare(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(".coordinator-local/\n", encoding="utf-8")
    _write(root, "seed.txt", "seed\n")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


def _committed_names(root: Path) -> set[str]:
    return set(_git(["show", "--name-only", "--format=", "HEAD"], root).split())


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_superseded_run_reaped_inside_ttl_with_baton_plan_and_evidence(bare):
    _foo_graph(bare)
    _record(bare, FOO_OLD, age=MID_AGE, sizing=FOO_SIZING)
    _record(bare, FOO_NEW, age=60, sizing=FOO_SIZING)

    out = _reap(bare)

    assert out["ok"] is True, out.get("error")
    assert out["reaped"] == [FOO_OLD]
    assert set(out["artifacts"][FOO_OLD]) == {FOO_SIZING, FOO_BATON, FOO_PLAN, FOO_EVIDENCE}
    assert _committed_names(bare) == {
        f"state/run-evidence/2026-10/{FOO_OLD}/outcome.json", FOO_SIZING, FOO_BATON, FOO_PLAN, FOO_EVIDENCE,
    } | _kept(FOO_OLD, "ask.md", "run.json", "halted.json")
    assert f"state/warp/{FOO_NEW}/ask.md" in _porcelain(bare)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_halt_marked_run_reaped_inside_ttl(bare):
    _record(bare, FOO_OLD, age=MID_AGE)
    marker = bare / "state" / "warp" / FOO_OLD / "halted.json"
    marker.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    os.utime(marker, (time.time() - MID_AGE,) * 2)

    out = _reap(bare)

    assert out["reaped"] == [FOO_OLD]
    assert _committed_names(bare) == {f"state/run-evidence/2026-10/{FOO_OLD}/outcome.json"} | _kept(
        FOO_OLD, "ask.md", "run.json", "halted.json"
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_unmarked_unsuperseded_run_inside_ttl_waits(bare):
    _record(bare, FOO_OLD, age=MID_AGE)

    out = _reap(bare)

    assert out["reaped"] == [] and out["committed_sha"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_late_modified_tracked_requirements_reaped_inside_ttl(bare):
    _record(bare, FOO_OLD, age=MID_AGE)
    req = bare / "state" / "warp" / FOO_OLD / "requirements.md"
    req.write_text("one\n", encoding="utf-8")
    _git(["add", "."], bare)
    _git(["commit", "-q", "-m", "run commit"], bare)
    write_seen_by_git(req, "two\n")
    os.utime(req, (time.time() - MID_AGE,) * 2)

    out = _reap(bare)

    assert out["reaped"] == [FOO_OLD]
    assert _committed_names(bare) == {f"state/run-evidence/2026-10/{FOO_OLD}/outcome.json"} | _kept(
        FOO_OLD, "requirements.md", "halted.json"
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_live_token_halted_run_is_skipped(bare):
    _record(bare, FOO_OLD, age=MID_AGE)
    marker = bare / "state" / "warp" / FOO_OLD / "halted.json"
    marker.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    os.utime(marker, (time.time() - MID_AGE,) * 2)
    run_token.mint(bare, FOO_OLD, SCRIPT, session_id="s")

    assert _reap(bare)["reaped"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_claimed_token_superseded_run_is_skipped(bare):
    _foo_graph(bare)
    _record(bare, FOO_OLD, age=MID_AGE, sizing=FOO_SIZING)
    _record(bare, FOO_NEW, age=60, sizing=FOO_SIZING)
    token = run_token.mint(bare, FOO_OLD, SCRIPT)
    assert run_token.redeem(bare, FOO_OLD, token, SCRIPT)

    assert _reap(bare)["reaped"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_peer_held_baton_is_skipped_and_named(bare, monkeypatch):
    from coordinator_core.session import scope

    _foo_graph(bare)
    _record(bare, FOO_OLD, age=MID_AGE, sizing=FOO_SIZING)
    _record(bare, FOO_NEW, age=60, sizing=FOO_SIZING)
    monkeypatch.setattr(
        scope, "contested_by_live_peers",
        lambda paths, sid, cwd=None: {p: ["peer"] if p == FOO_BATON else [] for p in paths},
    )

    out = _reap(bare, session_id="11111111-1111-4111-8111-111111111111")

    assert FOO_BATON not in _committed_names(bare)
    assert {"run_id": FOO_OLD, "reason": "peer-held", "path": FOO_BATON} in out["skipped"]
    assert FOO_BATON in _porcelain(bare)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_spawn_count_with_and_without_candidates(repo, monkeypatch):
    spawns = []
    real = subprocess.Popen

    class Counting(real):
        def __init__(self, *a, **k):
            spawns.append(a[0] if a else k.get("args"))
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", Counting)

    _reap(repo)
    with_candidates = len(spawns)
    spawns.clear()
    (repo / ".gitignore").write_text("state/warp/\n", encoding="utf-8")
    _reap(repo)

    assert len(spawns) == 1
    assert with_candidates <= LIMIT_WITH_CANDIDATES, with_candidates


def test_token_activity_window_decides_whether_a_token_is_live():
    now = 1_000_000.0
    fresh = {"run_id": FOO_NEW, "minted_at": now - 60}
    stale = {"run_id": FOO_NEW, "minted_at": now - ar.TOKENLESS_QUIET_SECONDS - 60}
    assert ar._token_active(Path("."), fresh, {}, now) is True
    assert ar._token_active(Path("."), stale, {}, now) is False
    assert ar._token_active(Path("."), stale, {FOO_NEW: now - 60}, now) is True


def test_artifact_runs_are_candidates_without_a_record_change():
    old = NOW - ar.TOKENLESS_QUIET_SECONDS - 10
    assert ar.abandoned_run_ids(set(), set(), ROOT, {"a": old}, NOW, artifact_runs={"a"}) == ["a"]
    assert ar.abandoned_run_ids(set(), set(), ROOT, {"a": old}, NOW) == []


def test_artifact_run_follows_the_same_ended_rule():
    changed: set[str] = set()
    kw = {"artifact_runs": {"a"}}
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_OLD}, NOW, halted={"a"}, **kw) == ["a"]
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_YOUNG}, NOW, halted={"a"}, **kw) == []
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": QUIET_OLD}, NOW, **kw) == []
    old = NOW - ar.TOKENLESS_QUIET_SECONDS - 10
    assert ar.abandoned_run_ids(changed, set(), ROOT, {"a": old}, NOW, **kw) == ["a"]
    assert ar.abandoned_run_ids(changed, {"a"}, ROOT, {"a": old}, NOW, **kw) == []


FOO_HANDOFF = "state/handoffs/foo.md"
FOO_SLICE = "state/sizings/foo-slice-1.yaml"
FOO_DELIVERY = f"docs/delivery/{FOO_OLD}.md"
FOO_ARTIFACTS = {FOO_PLAN, FOO_HANDOFF, FOO_EVIDENCE, FOO_DELIVERY, FOO_SLICE}


def _stranded_artifacts(root: Path, *, age: float) -> None:
    """A halted run whose record dir, sizing and baton landed, with the docs-stage output dirty."""
    _write(root, FOO_SIZING, f"baton: {FOO_BATON}\nplan: {FOO_PLAN}\n")
    _write(root, FOO_BATON, "baton\n")
    _record(root, FOO_OLD, age=age, sizing=FOO_SIZING)
    marker = root / "state" / "warp" / FOO_OLD / "halted.json"
    marker.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "halt"], root)
    stamp = f"sizing_object: {FOO_SIZING}\n"
    for rel in FOO_ARTIFACTS:
        _write(root, rel, f"---\n{stamp}---\nbody\n")
        os.utime(root / rel, (time.time() - age,) * 2)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dirty_artifacts_of_a_clean_record_dir_are_reaped_in_one_commit(bare):
    _stranded_artifacts(bare, age=MID_AGE)
    head = _git(["rev-parse", "HEAD"], bare).strip()

    out = _reap(bare)

    assert out["ok"] is True, out.get("error")
    assert out["reaped"] == [FOO_OLD]
    assert set(out["artifacts"][FOO_OLD]) == FOO_ARTIFACTS
    landed = set(_git(["diff", "--name-only", f"{head}..HEAD"], bare).split())
    assert landed == FOO_ARTIFACTS | {f"state/run-evidence/2026-10/{FOO_OLD}/outcome.json"}
    assert out["committed_sha"]
    assert _porcelain(bare) == set()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dirty_artifacts_of_a_live_run_stay_dirty(bare):
    _stranded_artifacts(bare, age=MID_AGE)
    run_token.mint(bare, FOO_OLD, SCRIPT, session_id="s")

    out = _reap(bare)

    assert out["reaped"] == [] and out["committed_sha"] is None
    assert {"run_id": FOO_OLD, "reason": "live-or-recent"} in out["skipped"]
    assert FOO_ARTIFACTS <= _porcelain(bare)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dry_run_reports_artifact_only_run(bare):
    _stranded_artifacts(bare, age=MID_AGE)

    out = _reap(bare, dry_run=True)

    assert out["reaped"] == [FOO_OLD] and out["committed_sha"] is None
    assert set(out["artifacts"][FOO_OLD]) == FOO_ARTIFACTS
    assert FOO_ARTIFACTS <= _porcelain(bare)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_unmarked_artifact_run_waits_out_the_tokenless_hour(bare):
    _stranded_artifacts(bare, age=MID_AGE)
    (bare / "state" / "warp" / FOO_OLD / "halted.json").unlink()
    _git(["add", "-A"], bare)
    _git(["commit", "-q", "-m", "unmark"], bare)

    assert _reap(bare)["reaped"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_dead_token_does_not_hold_the_sizing(bare):
    _foo_graph(bare)
    _record(bare, FOO_OLD, age=MID_AGE, sizing=FOO_SIZING)
    _record(bare, FOO_NEW, age=ar.TOKENLESS_QUIET_SECONDS + 600, sizing=FOO_SIZING)
    run_token.mint(bare, FOO_NEW, SCRIPT, sizing_rel=FOO_SIZING)
    path = run_token._record_path(bare, FOO_NEW)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - ar.TOKENLESS_QUIET_SECONDS - 600
    path.write_text(json.dumps(record), encoding="utf-8")
    old = record["minted_at"]
    os.utime(path, (old, old))

    out = _reap(bare)

    assert out["reaped"] == [FOO_OLD, FOO_NEW]
    assert FOO_SIZING in out["artifacts"][FOO_OLD]
    assert not [s for s in out["skipped"] if s.get("reason") == "sizing-held-by-live-token"]


def _aged_token(root: Path, run_id: str, age: float) -> None:
    run_token.mint(root, run_id, SCRIPT, session_id="s")
    path = run_token._record_path(root, run_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - age
    path.write_text(json.dumps(record), encoding="utf-8")
    os.utime(path, (record["minted_at"],) * 2)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_idle_held_token_run_is_reaped_and_its_token_released(bare):
    _record(bare, FOO_OLD, age=ar.TOKENLESS_QUIET_SECONDS + 600)
    _aged_token(bare, FOO_OLD, ar.TOKENLESS_QUIET_SECONDS + 600)

    dry = _reap(bare, dry_run=True)
    assert dry["reaped"] == [FOO_OLD]
    assert run_token.is_live(bare, FOO_OLD)

    out = _reap(bare)

    assert out["reaped"] == [FOO_OLD]
    assert not run_token.is_live(bare, FOO_OLD)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_active_held_token_run_is_still_skipped(bare):
    _record(bare, FOO_OLD, age=ar.TOKENLESS_QUIET_SECONDS + 600)
    run_token.mint(bare, FOO_OLD, SCRIPT, session_id="s")

    out = _reap(bare)

    assert out["reaped"] == []
    assert run_token.is_live(bare, FOO_OLD)


def test_abandon_run_needs_no_plan_path_for_a_plan_less_run(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run, op

    rid = "warp-xs-20261029T000000-abcdef"
    rdir = tmp_path / "state" / "warp" / rid
    rdir.mkdir(parents=True)
    (rdir / "run.json").write_text(json.dumps({"resumed_from": "ask-20261029T000000-aaaaaa"}), encoding="utf-8")

    out = op._dispatch_emit({"abandon_run": rid}, tmp_path)

    assert out["abandoned"] is True
    assert halted_run._read(rdir)["status"] == halted_run.STATUS_CLOSED


def _stale_run_with_journal(root: Path, home: Path, monkeypatch, *, journal_age: float) -> str:
    """A 0a07cc-shaped run: stale records and run-stage, owning-session journal naming the run."""
    from coordinator_core.group_em.idle_report import projects_dir_for

    run_id = "warp-live-20261001T000000-aaaaaa"
    session = "11111111-2222-3333-4444-555555555555"
    old = ar.TOKENLESS_QUIET_SECONDS + 600
    _record(root, run_id, age=old)
    stage = root / "state" / "warp" / run_id / "run-stage.json"
    stage.write_text(
        json.dumps({"stage": "review", "session_id": session, "last_activity_at": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    os.utime(stage, (time.time() - old, time.time() - old))
    wf = Path(projects_dir_for(str(root), str(home))) / session / "workflows"
    wf.mkdir(parents=True)
    journal = wf / "wf_1.json"
    journal.write_text(json.dumps({"run": run_id}), encoding="utf-8")
    os.utime(journal, (time.time() - journal_age, time.time() - journal_age))
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(home))
    return run_id


def test_run_with_fresh_owning_workflow_journal_but_stalled_stage_is_reaped(bare, tmp_path, monkeypatch):
    run_id = _stale_run_with_journal(bare, tmp_path / "home", monkeypatch, journal_age=60)

    out = _reap(bare)

    assert out["reaped"] == [run_id]


def test_run_with_fresh_own_stage_activity_is_skipped_live_workflow(bare, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from coordinator_core.session import liveness

    run_id = _stale_run_with_journal(bare, tmp_path / "home", monkeypatch, journal_age=60)
    stage = bare / "state" / "warp" / run_id / "run-stage.json"
    data = json.loads(stage.read_text(encoding="utf-8"))
    data["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    stage.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: True)

    out = _reap(bare)

    assert out["reaped"] == []
    assert {"run_id": run_id, "reason": "live-workflow"} in out["skipped"]
    assert not _committed_names(bare) & {f"state/warp/{run_id}/ask.md"}


def test_run_with_stale_owning_workflow_journal_is_still_reaped(bare, tmp_path, monkeypatch):
    run_id = _stale_run_with_journal(bare, tmp_path / "home", monkeypatch, journal_age=7200)

    out = _reap(bare)

    assert out["reaped"] == [run_id]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_run_ids_filter_reaps_only_the_named_run(repo):
    """example-retrieval-repo-8f 2026-11-01: a run_ids filter was ignored and the dry run listed the whole sweep."""
    out = _reap(repo, dry_run=True, run_ids=[STALE])
    assert out["reaped"] == [STALE]
    assert all(s["run_id"] != STALE2 for s in out["skipped"])


def test_run_ids_must_be_a_non_empty_list_of_strings(repo):
    assert "error" in _reap(repo, run_ids="x")
    assert "error" in _reap(repo, run_ids=[])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_stale_run_held_by_a_live_owner_is_never_reaped(repo, monkeypatch):
    """A long stage stamps nothing; a live owner with a non-terminal stage keeps the run."""
    monkeypatch.setattr(ar, "run_owner_holds", lambda root, r: r == STALE)
    out = _reap(repo, dry_run=True)
    assert STALE not in out["reaped"] and STALE2 in out["reaped"]


def _stage(root: Path, run_id: str, session_id: str) -> None:
    from datetime import datetime, timezone

    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run-stage.json").write_text(
        json.dumps({
            "stage": "staged", "session_id": session_id,
            "last_activity_at": datetime.now(timezone.utc).isoformat(),
        }),
        encoding="utf-8",
    )


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_staged_run_of_a_dead_owner_is_reaped_and_a_live_owner_is_kept(bare, monkeypatch):
    from coordinator_core.session import liveness

    dead, alive = "ask-20261001T000010-dead01", "ask-20261001T000011-live01"
    for run_id, sid in ((dead, "fe7a1a9f-0000-4000-8000-000000000001"), (alive, "fe7a1a9f-0000-4000-8000-000000000002")):
        _stage(bare, run_id, sid)
        _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid.endswith("2"))

    out = _reap(bare)

    assert out["reaped"] == [dead]
    assert {"run_id": alive, "reason": "live-workflow"} in out["skipped"]


def _abandoned_marker(root: Path, run_id: str, **extra) -> Path:
    marker = root / "state" / "warp" / run_id / "halted.json"
    marker.write_text(json.dumps({"status": "halted", "halted": "abandoned", **extra}), encoding="utf-8")
    return marker


def _fire_with_pid(monkeypatch, run_id: str, pid: int, birth) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    record = {"run_id": run_id, "state": "running", "pid": pid, "pid_birth": birth, "log_path": ""}
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: [record])


def test_abandoned_marker_whose_owner_reads_live_is_superseded_to_resumed_with_basis(bare, monkeypatch):
    from coordinator_core.ask_spool.record import pid_create_time
    from coordinator_core.session import liveness

    run_id = "ask-20261001T000020-sup001"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000003")
    _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    marker = _abandoned_marker(bare, run_id, sizing_rel=None)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    _fire_with_pid(monkeypatch, run_id, os.getpid(), pid_create_time(os.getpid()))

    out = _reap(bare, run_ids=[run_id])

    data = json.loads(marker.read_text(encoding="utf-8"))
    assert out["superseded"] == [run_id]
    assert data["status"] == "resumed" and data["superseded_basis"] == "pid+birth"
    assert run_id not in out["reaped"]


def test_abandoned_marker_with_an_unknown_owner_stays_abandoned(bare, monkeypatch):
    from coordinator_core.session import liveness

    run_id = "ask-20261001T000021-sup002"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000004")
    _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    marker = _abandoned_marker(bare, run_id)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)

    out = _reap(bare, run_ids=[run_id])

    assert "superseded" not in out
    assert json.loads(marker.read_text(encoding="utf-8"))["status"] == "halted"


def test_a_non_abandoned_halt_is_never_superseded_by_a_live_owner(bare, monkeypatch):
    from coordinator_core.ask_spool.record import pid_create_time

    run_id = "ask-20261001T000022-sup003"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000005")
    _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    marker = _abandoned_marker(bare, run_id)
    marker.write_text(json.dumps({"status": "halted", "halted": "red_gate"}), encoding="utf-8")
    _fire_with_pid(monkeypatch, run_id, os.getpid(), pid_create_time(os.getpid()))

    out = _reap(bare, run_ids=[run_id])

    assert "superseded" not in out
    assert json.loads(marker.read_text(encoding="utf-8"))["halted"] == "red_gate"


def test_dry_run_supersedes_nothing(bare, monkeypatch):
    from coordinator_core.ask_spool.record import pid_create_time

    run_id = "ask-20261001T000023-sup004"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000006")
    _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    marker = _abandoned_marker(bare, run_id)
    _fire_with_pid(monkeypatch, run_id, os.getpid(), pid_create_time(os.getpid()))

    out = _reap(bare, run_ids=[run_id], dry_run=True)

    assert "superseded" not in out
    assert json.loads(marker.read_text(encoding="utf-8"))["status"] == "halted"


def test_superseded_run_is_not_already_reaped_but_a_plain_abandoned_one_is(bare, monkeypatch):
    run_id = "ask-20261001T000025-sup005"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000008")
    marker = _abandoned_marker(bare, run_id)
    monkeypatch.setattr(ar.run_artifacts, "read_tracked_outcome", lambda root, rid: {"state": "abandoned"})

    assert ar._already_reaped(bare, run_id, None, set()) is True

    marker.write_text(json.dumps({"status": "resumed", "halted": "abandoned", "superseded_basis": "pid+birth"}), encoding="utf-8")

    assert ar._already_reaped(bare, run_id, None, set()) is False


def test_a_reap_probing_several_dead_owners_enumerates_processes_once(bare, monkeypatch):
    from coordinator_core.bash_guards import _host_probe
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.session import liveness
    from coordinator_core.warm import owner_liveness

    run_ids = [f"ask-20261001T00003{i}-bat00{i}" for i in range(3)]
    records = []
    for i, run_id in enumerate(run_ids):
        _stage(bare, run_id, f"fe7a1a9f-0000-4000-8000-00000000010{i}")
        _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
        _abandoned_marker(bare, run_id)
        records.append({"run_id": run_id, "state": "running", "pid": 900000 + i, "pid_birth": 1.0, "log_path": ""})
    calls: list[int] = []
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: records)
    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: False)
    monkeypatch.setattr(_host_probe, "snapshot", lambda: calls.append(1) or [])

    _reap(bare, run_ids=run_ids)

    assert calls == [1]


def test_live_pid_owner_with_a_stale_session_registry_is_not_reaped(bare, monkeypatch):
    from coordinator_core.ask_spool.record import pid_create_time
    from coordinator_core.session import liveness

    run_id = "ask-20261001T000024-live02"
    _stage(bare, run_id, "fe7a1a9f-0000-4000-8000-000000000007")
    _record(bare, run_id, age=run_token.TTL_SECONDS + 3600)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    _fire_with_pid(monkeypatch, run_id, os.getpid(), pid_create_time(os.getpid()))

    out = _reap(bare)

    assert run_id not in out["reaped"]
    assert {"run_id": run_id, "reason": "live-workflow"} in out["skipped"]
    assert not (bare / "state" / "warp" / run_id / "halted.json").exists()


def test_reap_whose_records_already_match_head_is_ok(bare, monkeypatch):
    from coordinator_core.warm import entry_seam

    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    monkeypatch.setattr(
        entry_seam, "reentrant_dispatch",
        lambda *a, **k: {"committed": False, "error": "nothing to commit -- all 2 path(s) already match HEAD.",
                         "nothing_to_commit": True},
    )

    out = _reap(bare)

    assert out["ok"] is True
    assert out["reaped"] == [STALE]
    assert "error" not in out


def test_reap_commit_that_fails_for_another_reason_stays_an_error(bare, monkeypatch):
    from coordinator_core.warm import entry_seam

    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    monkeypatch.setattr(entry_seam, "reentrant_dispatch", lambda *a, **k: {"committed": False, "error": "boom"})

    out = _reap(bare)

    assert out["ok"] is False


class _TimedOut:
    ok = False
    timed_out = True
    returncode = -1
    stderr = ""
    stdout_bytes = b""


def test_named_run_status_is_scoped_to_that_runs_paths(bare, monkeypatch):
    seen: list = []
    monkeypatch.setattr(ar, "run_git", lambda argv, **k: seen.append(argv) or _TimedOut())

    _reap(bare, run_ids=[STALE])

    specs = seen[0][seen[0].index("--") + 1:]
    assert specs == [f":(literal)state/warp/{STALE}/"]


def test_unscoped_reap_status_still_spans_every_root(bare, monkeypatch):
    seen: list = []
    monkeypatch.setattr(ar, "run_git", lambda argv, **k: seen.append(argv) or _TimedOut())

    out = _reap(bare)

    assert len(seen[0][seen[0].index("--") + 1:]) == len(ar.STATUS_ROOTS)
    assert out["ok"] is False and "failed" in out["error"]


def test_named_run_status_timeout_is_a_deferred_reap_not_a_failure(bare, monkeypatch):
    monkeypatch.setattr(ar, "run_git", lambda argv, **k: _TimedOut())

    out = _reap(bare, run_ids=[STALE])

    assert out["ok"] is True and out["status_deferred"] is True
    assert out["reaped"] == [] and out["committed_sha"] is None
    assert out["skipped"] == [{"run_id": STALE, "reason": "status-unavailable"}]
    assert "timed out" in out["note"]


def test_abandon_whose_status_times_out_keeps_the_halt_marker_and_is_accepted(bare, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run

    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    monkeypatch.setattr(ar, "run_git", lambda argv, **k: _TimedOut())

    out = minted_run._abandon(bare, STALE, False)

    assert out["ok"] is True and out["refusal"] is None
    assert out["abandonment"] == "accepted" and out["skip_reason"] == "status-unavailable"
    assert "reap deferred" in out["note"]
    assert (bare / "state" / "warp" / STALE / "halted.json").exists()


MINTED = "ask-20261001T000020-aaaa20"
MINTED_YOUNG = "ask-20261001T000021-bbbb21"


def _minted(root: Path, run_id: str, *, age: float) -> None:
    from datetime import datetime, timezone

    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (rec / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "session_id": None, "started_at": stamp, "last_activity_at": stamp}),
        encoding="utf-8",
    )


def _commit_all(root: Path) -> None:
    _git(["add", "-A", "-f", "."], root)
    _git(["commit", "-q", "-m", "clean"], root)


def _tree_state(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def test_minted_never_fired_run_with_clean_record_files_is_reaped(bare):
    _minted(bare, MINTED, age=ar.QUIET_SECONDS + 300)
    _minted(bare, MINTED_YOUNG, age=60)
    _commit_all(bare)
    assert _porcelain(bare) == set()

    out = _reap(bare)

    assert out["ok"] is True
    assert out["reaped"] == [MINTED]
    assert out["committed_sha"] == _git(["rev-parse", "HEAD"], bare).strip()
    assert _committed_names(bare) == {f"state/run-evidence/2026-10/{MINTED}/outcome.json"} | _kept(MINTED, "halted.json")
    assert json.loads((bare / f"state/run-evidence/2026-10/{MINTED}/outcome.json").read_text())["state"] == "halted"


def test_minted_run_with_a_live_token_is_not_reaped(bare):
    _minted(bare, MINTED, age=ar.QUIET_SECONDS + 300)
    _commit_all(bare)
    run_token.mint(bare, MINTED, SCRIPT, session_id="s")

    assert _reap(bare)["reaped"] == []


def test_second_call_on_a_host_repo_reaps_nothing_and_writes_nothing(bare):
    _minted(bare, MINTED, age=ar.QUIET_SECONDS + 300)
    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    _commit_all(bare)
    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    (bare / "state" / "warp" / STALE / "ask.md").write_text("rewritten\n", encoding="utf-8")
    old = time.time() - run_token.TTL_SECONDS - 3600
    os.utime(bare / "state" / "warp" / STALE / "ask.md", (old, old))

    first = _reap(bare)
    assert set(first["reaped"]) == {MINTED, STALE}
    head, before = _git(["rev-parse", "HEAD"], bare), _tree_state(bare)
    dirty = _porcelain(bare)

    second = _reap(bare)

    assert second["reaped"] == [] and second["committed_sha"] is None
    assert _git(["rev-parse", "HEAD"], bare) == head
    assert _tree_state(bare) == before
    assert _porcelain(bare) == dirty


@pytest.mark.foreign_repo
def test_non_host_repo_writes_nothing_before_the_host_check_and_second_call_is_a_noop(bare, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_close

    _minted(bare, MINTED, age=ar.QUIET_SECONDS + 300)
    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)
    _commit_all(bare)
    ask = bare / "state" / "warp" / STALE / "ask.md"
    ask.write_text("tracked and dirty\n", encoding="utf-8")
    old = time.time() - run_token.TTL_SECONDS - 3600
    os.utime(ask, (old, old))
    _aged_token(bare, STALE, run_token.TTL_SECONDS + 3600)

    def _no_write(*a, **k):
        raise AssertionError("write before the host check")

    monkeypatch.setattr(run_token, "discard", _no_write)
    monkeypatch.setattr(run_close, "close_builds_held_after", _no_write)
    head = _git(["rev-parse", "HEAD"], bare)

    first = _reap(bare)

    assert set(first["reaped"]) == {MINTED, STALE}
    assert {"run_id": STALE, "reason": ar.process_artifact_policy.WITHHELD_REASON,
            "path": f"state/warp/{STALE}/ask.md"} in first["skipped"]
    assert first["committed_sha"] is None and _git(["rev-parse", "HEAD"], bare) == head
    assert not (bare / "archive").exists()
    assert ask.read_text(encoding="utf-8") == "tracked and dirty\n"
    before = _tree_state(bare)

    second = _reap(bare)

    assert second["reaped"] == [] and second["committed_sha"] is None
    assert _tree_state(bare) == before
    assert _git(["rev-parse", "HEAD"], bare) == head


LANDED = "ask-20261001T000030-aaaa30"
SHIPPED = "ask-20261001T000031-bbbb31"
DIRTY_TERMINAL = ("landed", "stage"), ("shipped", "stage"), ("landed", "halted"), ("landed", "outcome")


def _terminal_run(root: Path, run_id: str, state: str, source: str) -> None:
    """An aged, tokenless run whose terminal outcome is ``state``, recorded in ``source``."""
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    if source == "stage":
        (rec / "run-stage.json").write_text(json.dumps({"stage": state, "session_id": None}), encoding="utf-8")
    elif source == "halted":
        (rec / "halted.json").write_text(json.dumps({"status": state}), encoding="utf-8")
    else:
        out = root / "state" / "run-evidence" / run_id / "outcome.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"run_id": run_id, "state": state}), encoding="utf-8")
    _record(root, run_id, age=run_token.TTL_SECONDS + 3600)


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("state,source", DIRTY_TERMINAL)
def test_landed_or_shipped_run_is_never_marked_abandoned(bare, state, source):
    """A run whose record says landed/shipped may be cleaned up, but never reads abandoned."""
    _terminal_run(bare, LANDED, state, source)

    out = _reap(bare)

    assert out["ok"] is True
    outcome = json.loads((bare / ar.run_artifacts.outcome_locate(bare, LANDED)).read_text(encoding="utf-8"))
    assert outcome["state"] == state
    assert "halt_kind" not in outcome
    body = _git(["log", "-1", "--format=%B"], bare)
    assert "abandoned" not in body
    assert ar._already_reaped(bare, LANDED, None, set()) is False


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_terminal_runs_do_not_taint_the_abandoned_ones_in_one_reap(bare):
    _terminal_run(bare, LANDED, "landed", "stage")
    _record(bare, STALE, age=run_token.TTL_SECONDS + 3600)

    out = _reap(bare)

    assert set(out["reaped"]) == {LANDED, STALE}
    read = lambda r: json.loads((bare / ar.run_artifacts.outcome_locate(bare, r)).read_text(encoding="utf-8"))
    assert read(LANDED)["state"] == "landed" and read(STALE)["state"] == "halted"
    body = _git(["log", "-1", "--format=%B"], bare)
    assert STALE in body.splitlines()[0] and LANDED not in body.splitlines()[0]


REAL = "ask-20261120T085435-6fe5b0"
REAL_SIZING = "state/sizings/2026-11/2026-11-20-readout-members-ran-g2-g3-6fe5b0.yaml"


def _real_shape(root: Path, *, status: str, sizing_run_id: str) -> None:
    """The 6fe5b0 record: stage staged/executing, no halted.json or outcome, a manifest and run.json
    naming a sizing that reads shipped under the ``.workflow`` run id."""
    rec = root / "state" / "warp" / REAL
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "phase": "executing", "session_id": None}), encoding="utf-8",
    )
    (rec / "manifest.json").write_text(json.dumps({"run_dir": f"scratch/warp/{REAL}"}), encoding="utf-8")
    _write(root, REAL_SIZING, f"status: {status}  # draft | shipped\nrun_state:\n  run_id: \"{sizing_run_id}\"\n")
    _record(root, REAL, age=run_token.TTL_SECONDS + 3600, sizing=REAL_SIZING)


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("suffix", [".workflow", ""])
def test_staged_run_whose_sizing_shipped_is_not_abandoned(bare, suffix):
    _real_shape(bare, status="shipped", sizing_run_id=REAL + suffix)

    out = _reap(bare)

    assert out["ok"] is True
    outcome = json.loads((bare / ar.run_artifacts.outcome_locate(bare, REAL)).read_text(encoding="utf-8"))
    assert outcome["state"] == "shipped" and "halt_kind" not in outcome
    assert "abandoned" not in _git(["log", "-1", "--format=%B"], bare)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_staged_run_whose_sizing_is_unshipped_reads_halted_so_it_can_resume(bare):
    _real_shape(bare, status="routed", sizing_run_id=REAL + ".workflow")

    _reap(bare)

    outcome = json.loads((bare / ar.run_artifacts.outcome_locate(bare, REAL)).read_text(encoding="utf-8"))
    assert outcome["state"] == "halted" and outcome[ar.REAPED_AT_FIELD]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_closed_halt_marker_reads_closed_never_shipped_or_abandoned(bare):
    _terminal_run(bare, LANDED, "closed", "halted")

    out = _reap(bare)

    assert out["ok"] is True and LANDED in out["reaped"]
    outcome = json.loads((bare / ar.run_artifacts.outcome_locate(bare, LANDED)).read_text(encoding="utf-8"))
    assert outcome["state"] == "closed" and "halt_kind" not in outcome
    assert "abandoned" not in _git(["log", "-1", "--format=%B"], bare)
    assert ar._already_reaped(bare, LANDED, None, set()) is True
    again = _reap(bare)
    assert again["reaped"] == [] and again["committed_sha"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("source", ["halted.json", "manifest.json"])
def test_outcome_takes_sizing_rel_from_halted_or_manifest_when_run_json_is_absent(bare, source):
    _terminal_run(bare, LANDED, "closed", "halted")
    rec = bare / "state" / "warp" / LANDED
    (rec / "run.json").unlink(missing_ok=True)
    named = "state/sizings/2026-11/2026-11-01-x.yaml"
    if source == "halted.json":
        (rec / "halted.json").write_text(json.dumps({"status": "closed", "sizing_rel": named}), encoding="utf-8")
    else:
        (rec / "manifest.json").write_text(json.dumps({"sizing_rel": named}), encoding="utf-8")

    _reap(bare)

    outcome = json.loads((bare / ar.run_artifacts.outcome_locate(bare, LANDED)).read_text(encoding="utf-8"))
    assert outcome["state"] == "closed" and outcome["sizing_rel"] == named


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_singular_run_id_scopes_the_reap_to_that_run(repo):
    out = _reap(repo, dry_run=True, run_id=STALE)

    assert out["reaped"] == [STALE]


@pytest.mark.parametrize("bad", ["", None, ["a", "b"], 7])
def test_a_malformed_singular_run_id_is_refused_not_widened(repo, bad):
    out = _reap(repo, dry_run=True, run_id=bad)

    assert "error" in out and "run_id" in out["error"]


def test_run_id_beside_run_ids_is_refused(repo):
    out = _reap(repo, dry_run=True, run_id=STALE, run_ids=[STALE2])

    assert "error" in out


def _settle_owner(monkeypatch, state: str) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.warm import live_runs, owner_liveness

    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: False)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: False)
    monkeypatch.setattr(live_runs, "_owner_inputs", lambda *a, **k: ([], None))
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **k: owner_liveness.OwnerVerdict(state, "test"))


@pytest.mark.parametrize("state,settled", [("dead", True), ("unknown", False), ("live", False)])
def test_mark_abandoned_if_stopped_settles_only_a_dead_owner(tmp_path, monkeypatch, state, settled):
    (tmp_path / ".git").mkdir()
    run_id = "ask-20261216T000000-settle1"
    _stage(tmp_path, run_id, "fe7a1a9f-0000-4000-8000-000000000003")
    _settle_owner(monkeypatch, state)

    assert ar.mark_abandoned_if_stopped(tmp_path, run_id) is settled
    assert (tmp_path / "state" / "warp" / run_id / "halted.json").exists() is settled


def test_mark_abandoned_if_stopped_leaves_a_run_with_a_closed_marker(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    run_id = "ask-20261216T000000-settle2"
    _stage(tmp_path, run_id, "fe7a1a9f-0000-4000-8000-000000000004")
    marker = tmp_path / "state" / "warp" / run_id / "halted.json"
    marker.write_text(json.dumps({"status": "closed"}), encoding="utf-8")
    _settle_owner(monkeypatch, "dead")

    assert ar.mark_abandoned_if_stopped(tmp_path, run_id) is False
    assert json.loads(marker.read_text(encoding="utf-8")) == {"status": "closed"}


def _halt_marked(root: Path, **marker) -> dict:
    """Reap a quiet run whose halted.json carries `marker`; returns its tracked outcome."""
    _record(root, FOO_OLD, age=MID_AGE)
    path = root / "state" / "warp" / FOO_OLD / "halted.json"
    path.write_text(json.dumps(marker), encoding="utf-8")
    os.utime(path, (time.time() - MID_AGE,) * 2)
    assert _reap(root)["reaped"] == [FOO_OLD]
    return json.loads((root / ar.run_artifacts.outcome_locate(root, FOO_OLD)).read_text(encoding="utf-8"))


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_a_reaped_run_with_its_own_halt_stays_halted_and_restartable(bare, status):
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    outcome = _halt_marked(bare, status=status, halted="ledger-check")

    assert (outcome["state"], outcome["halt_kind"]) == ("halted", "ledger-check") and outcome["reaped_at"]
    assert "Halted-By: abandoned" not in _git(["log", "-1", "--format=%B"], bare)
    assert unlanded_ask._fresh_stop(bare, FOO_OLD, {}) is None
    assert _reap(bare)["reaped"] == []


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("kind", ["abandoned", "abandoned_at_minted", None])
def test_a_run_the_engine_found_dead_reads_halted_never_abandoned(bare, kind):
    from coordinator_core.ops.dispatch_emit import pause_resume, unlanded_ask

    pause_resume.stamp_retest_since(bare, time.time() - 2 * MID_AGE)
    died = datetime.fromtimestamp(time.time() - MID_AGE, timezone.utc).isoformat()
    outcome = _halt_marked(bare, status="halted", halted=kind, last_signal_at=died)
    assert outcome["state"] == "halted" and outcome[ar.REAPED_AT_FIELD]
    assert unlanded_ask._fresh_stop(bare, FOO_OLD, {}) is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_run_its_em_abandoned_reads_abandoned(bare):
    from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

    assert _halt_marked(bare, status="halted", halted="abandoned", reason=ABANDON_REASON)["state"] == "abandoned"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_reaped_halted_run_with_a_newer_file_is_judged_again(bare):
    _halt_marked(bare, status="halted", halted="ledger-check")
    outcome = bare / ar.run_artifacts.outcome_locate(bare, FOO_OLD)

    at = outcome.stat().st_mtime
    assert ar._already_reaped(bare, FOO_OLD, None, set()) and ar._already_reaped(bare, FOO_OLD, at, set())
    assert not ar._already_reaped(bare, FOO_OLD, at + 1, set())


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("cutoff_age,stop", [(DEAD_AGE / 2, "abandoned"), (2 * DEAD_AGE, None)], ids=["died-before", "died-after"])
def test_a_reaped_run_restarts_by_when_it_died_not_by_when_it_was_reaped(bare, cutoff_age, stop):
    # trap: the marker's own `halted_at` is the reap, always after the cut-off: every old dead run would restart.
    from coordinator_core.ops.dispatch_emit import pause_resume, unlanded_ask

    now = time.time()
    pause_resume.stamp_retest_since(bare, now - cutoff_age)
    _record(bare, FOO_OLD, age=DEAD_AGE)
    assert not (bare / "state" / "warp" / FOO_OLD / "halted.json").exists()

    assert _reap(bare)["reaped"] == [FOO_OLD]

    marker = json.loads((bare / "state" / "warp" / FOO_OLD / "halted.json").read_text(encoding="utf-8"))
    assert pause_resume._epoch(marker["halted_at"]) >= now - 1
    assert abs(pause_resume._epoch(marker["last_signal_at"]) - (now - DEAD_AGE)) < 60
    assert unlanded_ask._fresh_stop(bare, FOO_OLD, {}) == stop


def test_the_last_sign_of_life_is_the_later_of_stage_stamp_and_record_file(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run, pause_resume

    def signal(name, stage, file_age):
        rec = tmp_path / name
        rec.mkdir()
        if stage is not None:
            stamp = datetime.fromtimestamp(now - stage, timezone.utc).isoformat()
            (rec / "run-stage.json").write_text(json.dumps({"stage": "executing", "last_activity_at": stamp}), encoding="utf-8")
        if file_age is not None:
            (rec / "run.json").write_text("{}", encoding="utf-8")
            os.utime(rec / "run.json", (now - file_age,) * 2)
        halted_run.write_halt_marker(rec, halted="abandoned_at_minted", sizing_rel=None, reason="found dead")
        return pause_resume._epoch(json.loads((rec / "halted.json").read_text(encoding="utf-8")).get("last_signal_at"))

    now = time.time()
    assert abs(signal("stage", 500, 9000) - (now - 500)) < 2
    assert abs(signal("file", 9000, 500) - (now - 500)) < 2
    assert abs(signal("fresh-file-old-stamp", 9000, None) - (now - 9000)) < 2
    assert signal("none", None, None) is None
