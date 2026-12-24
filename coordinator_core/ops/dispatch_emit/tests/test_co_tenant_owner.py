"""co_tenant_owner: owner attribution and the park / typed-cause resolution over real run-token, index and halt records."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_run, halted_withheld_index, live_run_index, run_token, stage_wait
from coordinator_core.testing import git_setup


def _day(days_ago: int) -> str:
    """A run-id date stamp `days_ago` days back: a halted run's index entry goes stale past `halted_withheld_index.stale_after_days`."""
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y%m%d")


PEER = "coordinator_core/ops/dispatch_emit/run_order.py"
WAITER = f"ask-{_day(4)}T100000-aaaaaa"
OWNER = f"ask-{_day(4)}T101000-bbbbbb"
KIN = f"ask-{_day(4)}T102000-cccccc"
SIZING = "state/sizings/2026-11/x-aaaaaa.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _exc(peer: str = PEER):
    return SimpleNamespace(importer="a.py", peer=peer, symbol="run_order", module="coordinator_core.run_order", missing="module")


def _live(repo: Path, run_id: str, footprint=(PEER,), sizing: str = "") -> None:
    run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=f"sess-{run_id}", sizing_rel=sizing or None)
    live_run_index.stage(repo, run_id, list(footprint), time.time())


def _halt(repo: Path, run_id: str, withheld=(PEER,), call: str = "coordinator-invoke engine-ask --resume") -> None:
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True)
    marker = {"status": "halted", "run_artifacts": {"withheld": {p: "kept" for p in withheld}}}
    if call:
        marker["next_action"] = {"call": call}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def test_live_owner_found_by_footprint(repo) -> None:
    _live(repo, OWNER)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": OWNER, "state": "live"}


def test_owner_of_path_a_run_does_not_hold_is_none(repo) -> None:
    _live(repo, OWNER, footprint=("other.py",))
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


def test_run_with_expired_token_is_not_a_live_owner(repo) -> None:
    _live(repo, OWNER)
    run_token.discard(repo, OWNER)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] is None


def test_self_and_chain_kin_are_never_the_owner(repo) -> None:
    _live(repo, WAITER, sizing=SIZING)
    _live(repo, KIN, sizing=SIZING)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    _live(repo, OWNER, sizing="state/sizings/2026-11/y-bbbbbb.yaml")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["run_id"] == OWNER


def test_live_run_parked_behind_the_waiter_is_not_its_owner(repo) -> None:
    _live(repo, OWNER)
    stage_wait.park(repo, OWNER, [WAITER], [PEER])
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


def test_halted_run_is_attributed_but_never_the_owner(repo) -> None:
    _halt(repo, OWNER)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)


def test_resumed_marker_is_not_a_halted_owner(repo) -> None:
    _halt(repo, OWNER)
    marker = repo / "state" / "warp" / OWNER / "halted.json"
    marker.write_text(json.dumps({"status": "resumed", "run_artifacts": {"withheld": {PEER: "kept"}}}), encoding="utf-8")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] is None


def test_live_owner_wins_over_halted(repo) -> None:
    _halt(repo, KIN.replace("cccccc", "dddddd"))
    _live(repo, OWNER)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] == "live"


def test_resolve_live_owner_parks_with_session_and_sizing(repo) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    _live(repo, OWNER, sizing="state/sizings/2026-11/y-bbbbbb.yaml")
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out == {
        "parked": "co-tenant-wait", "owner": OWNER,
        "module": "coordinator_core.run_order", "symbol": "run_order", "importer": "a.py",
    }
    record = stage_wait.read(repo, WAITER)
    assert record["blockers"] == [OWNER]
    assert (record["session_id"], record["sizing_rel"], record["reason"]) == ("waiter-sess", SIZING, "co-tenant-wait")
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, OWNER)] == [WAITER]


def test_resolve_halted_holder_returns_typed_cause_naming_the_peer_run_and_no_park(repo) -> None:
    _halt(repo, OWNER, call="coordinator-invoke engine-ask X")
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and out["peer_runs"] == [OWNER]
    assert "parked" not in out and "owner_refire" not in out
    assert stage_wait.read(repo, WAITER) is None


def test_resolve_halted_owner_names_the_closure_of_call_as_its_remedy(repo) -> None:
    _halt(repo, OWNER)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["remedy"] == co_tenant_owner.closure_remedy(WAITER)
    assert out["remedy"] == "coordinator-invoke dispatch.land_run '" + json.dumps({"closure_of": WAITER}) + "'"


def test_resolve_halted_and_live_owner_of_one_path_parks_behind_the_live_one_with_no_closure_remedy(repo) -> None:
    _halt(repo, KIN)
    _live(repo, OWNER)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["parked"] == "co-tenant-wait" and out["owner"] == OWNER
    assert "remedy" not in out


def test_resolve_with_no_halted_owner_carries_no_remedy(repo) -> None:
    assert "remedy" not in co_tenant_owner.resolve(repo, WAITER, _exc())


def test_resolve_without_owner_refuses_typed_and_parks_nothing(repo) -> None:
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None
    assert out["module"] == "coordinator_core.run_order"
    assert stage_wait.read(repo, WAITER) is None


def _halt_co_tenant(repo: Path, run_id: str, withheld) -> None:
    _halt(repo, run_id, withheld)
    marker = repo / "state" / "warp" / run_id / "halted.json"
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["halted"] = "co_tenant_wait"
    marker.write_text(json.dumps(data), encoding="utf-8")


def test_resolve_two_halted_runs_sharing_a_path_hold_nothing_so_no_cycle(repo) -> None:
    _halt_co_tenant(repo, WAITER, ("a_only.py", "shared.py"))
    _halt_co_tenant(repo, OWNER, (PEER, "shared.py"))
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and out["peer_runs"] == [OWNER]
    assert "parked" not in out and "cycle" not in out
    assert out["module"] == "coordinator_core.run_order"
    assert stage_wait.read(repo, WAITER) is None


def test_resolve_live_owner_parked_behind_the_needer_is_a_cycle_not_untyped(repo) -> None:
    _live(repo, OWNER)
    stage_wait.park(repo, OWNER, [WAITER], [PEER])
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_cycle" and out["owner"] == OWNER and out["cycle"] == [WAITER, OWNER]
    assert "parked" not in out
    assert stage_wait.read(repo, WAITER) is None


def test_resolve_live_owner_without_a_back_edge_still_parks(repo) -> None:
    _live(repo, OWNER)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["parked"] == "co-tenant-wait" and "cause" not in out


def test_resolve_halted_co_tenant_holder_is_typed_not_a_halted_owner_cause(repo) -> None:
    _halt_co_tenant(repo, OWNER, (PEER,))
    assert co_tenant_owner.resolve(repo, WAITER, _exc())["cause"] == "co_tenant_dependency"


OWNER_SIZING = "state/sizings/2026-11/x-bbbbbb.yaml"
SUCCESSOR = f"warp-x-bbbbbb-{_day(4)}T110000-abcdef"


def _halt_bound(repo: Path, run_id: str, sizing: str = OWNER_SIZING) -> None:
    _halt(repo, run_id)
    marker = repo / "state" / "warp" / run_id / "halted.json"
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["sizing_rel"] = sizing
    marker.write_text(json.dumps(data), encoding="utf-8")


def _stage(repo: Path, run_id: str, stage: str) -> None:
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "last_activity_at": "2026-11-21T11:00:00Z"}), encoding="utf-8")


def test_superseded_halted_record_with_landed_successor_is_no_owner_and_no_halt(repo) -> None:
    _halt_bound(repo, OWNER)
    _stage(repo, SUCCESSOR, "landed")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None


def test_landed_ask_record_of_the_same_sizing_hex_releases_the_halted_owner(repo) -> None:
    _halt_bound(repo, OWNER)
    _stage(repo, f"ask-{_day(4)}T110000-bbbbbb", "landed")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


def test_halted_record_with_unlanded_or_older_successor_is_still_no_owner_but_stays_attributed(repo) -> None:
    _halt_bound(repo, OWNER)
    _stage(repo, SUCCESSOR, "halted")
    _stage(repo, f"warp-x-bbbbbb-{_day(4)}T090000-123456", "landed")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)


def test_halted_reply_carries_no_halted_owner_chain_or_age(repo) -> None:
    _halt_bound(repo, OWNER)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency"
    assert not {"chain", "owner_halted_age_s", "owner_refire"} & set(out)


def test_owner_of_keeps_the_waiting_run_only_on_request(repo) -> None:
    _live(repo, OWNER)
    stage_wait.park(repo, OWNER, [WAITER], [PEER])
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] is None
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER, include_waiting=True) == {"run_id": OWNER, "state": "live"}


def test_owner_consumed_between_attribution_and_park_leaves_no_orphan(repo, monkeypatch) -> None:
    _live(repo, OWNER)
    real_park = stage_wait.park

    def park_then_owner_lands(*args, **kwargs):
        record = real_park(*args, **kwargs)
        run_token.consume(repo, OWNER)
        return record

    monkeypatch.setattr(stage_wait, "park", park_then_owner_lands)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None
    assert stage_wait.read(repo, WAITER) is None


def _halt_as(repo: Path, run_id: str, status: str, sizing: str = SIZING) -> None:
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    marker = {"status": status, "sizing_rel": sizing, "run_artifacts": {"withheld": {PEER: "kept"}}}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def test_superseded_marker_without_landed_successor_is_attributed_never_the_owner(repo) -> None:
    _halt_as(repo, OWNER, "halted")
    assert halted_run.mark_superseded_by_refire(
        repo / "state" / "warp" / OWNER, prior_engine=None, engine=None, at="2026-11-24T00:00:00Z",
    )
    for entry_file in (repo / halted_withheld_index.INDEX_DIR).glob("*.json"):
        entry_file.unlink()
    halted_withheld_index.rebuild(repo)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None
    assert stage_wait.read(repo, WAITER) is None


def test_refire_supersede_keeps_the_attribution_and_the_owner_stays_none(repo) -> None:
    _halt_as(repo, OWNER, "halted")
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)
    assert halted_run.mark_superseded_by_refire(
        repo / "state" / "warp" / OWNER, prior_engine=None, engine=None, at="2026-11-24T00:00:00Z",
    )
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)


def test_superseded_marker_with_landed_successor_is_still_no_owner(repo) -> None:
    _halt_as(repo, OWNER, "superseded")
    successor = f"ask-{_day(4)}T110000-aaaaaa"
    _stage(repo, successor, "landed")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] is None


def test_live_launcherless_halt_marked_owner_gets_the_typed_cause_not_a_park(repo) -> None:
    _live(repo, OWNER)
    _halt_as(repo, OWNER, "halted")
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and out["peer_runs"] == [OWNER]
    assert "parked" not in out and stage_wait.read(repo, WAITER) is None


def test_live_owner_without_a_halt_marker_still_parks(repo) -> None:
    _live(repo, OWNER)
    assert co_tenant_owner.resolve(repo, WAITER, _exc())["parked"] == "co-tenant-wait"


def test_proceeded_without_run_is_not_returned_as_owner(repo) -> None:
    _live(repo, OWNER)
    _halt_as(repo, KIN, "halted")
    stage_wait.park(repo, WAITER, [KIN], [PEER])
    path = stage_wait._path(repo, WAITER)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["proceeded_without"] = [OWNER, KIN]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


STRANDED = f"warp-x-bbbbbb-{_day(2)}T063338-a99119"


def _declare(repo: Path, run_id: str, declared, sizing: str = OWNER_SIZING, at_ns: int | None = None, paths=()) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    halted_withheld_index.add_run(repo, run_id, paths, sizing_rel=sizing, declared=declared, at_ns=at_ns)


def test_stranded_staged_run_without_marker_or_launcher_is_attributed_never_the_owner(repo) -> None:
    _declare(repo, STRANDED, ("coordinator_core/ops/dispatch_emit",), paths=(PEER,))
    _stage(repo, STRANDED, "staged")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and out["peer_runs"] == [STRANDED]
    assert stage_wait.read(repo, WAITER) is None


def test_staged_run_with_a_live_token_is_not_stranded(repo) -> None:
    _declare(repo, STRANDED, ("coordinator_core/ops/dispatch_emit",), paths=(PEER,))
    _stage(repo, STRANDED, "staged")
    run_token.mint(repo, STRANDED, "s.mjs", marker=True, session_id="sess", sizing_rel=OWNER_SIZING)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["run_id"] is None


def test_unmarked_run_not_staged_is_not_an_owner(repo) -> None:
    _declare(repo, STRANDED, ("coordinator_core/ops/dispatch_emit",), paths=(PEER,))
    _stage(repo, STRANDED, "executing")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["run_id"] is None


def _halt_declared_only(repo: Path, run_id: str) -> None:
    _halt_bound(repo, run_id)
    marker = repo / "state" / "warp" / run_id / "halted.json"
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["run_artifacts"] = {"withheld": {}}
    marker.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("age_ns", [-(10**9), 10**9])
def test_marked_dead_run_with_the_path_only_in_its_footprint_is_never_the_owner(repo, age_ns) -> None:
    peer_file = repo / PEER
    peer_file.parent.mkdir(parents=True)
    peer_file.write_text("x", encoding="utf-8")
    _halt_declared_only(repo, OWNER)
    _declare(repo, OWNER, ("coordinator_core/ops/dispatch_emit",), at_ns=peer_file.stat().st_mtime_ns + age_ns)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None
    assert stage_wait.read(repo, WAITER) is None


def test_stranded_run_with_the_path_only_in_its_footprint_is_never_the_owner(repo) -> None:
    _declare(repo, STRANDED, ("coordinator_core/ops/dispatch_emit", PEER))
    _stage(repo, STRANDED, "staged")
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None


def test_footprint_only_run_is_not_attributed_but_the_run_that_recorded_the_write_is(repo) -> None:
    _declare(repo, STRANDED, ("coordinator_core/ops/dispatch_emit",), at_ns=time.time_ns())
    _stage(repo, STRANDED, "staged")
    _halt(repo, OWNER)
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)


def test_marked_run_that_kept_the_path_without_withholding_it_is_attributed_never_the_owner(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_kept

    _halt_declared_only(repo, OWNER)
    _declare(repo, OWNER, ("coordinator_core/ops/dispatch_emit",))
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == ()
    monkeypatch.setattr(co_tenant_kept, "kept_paths", lambda root, rid: frozenset({PEER}))
    assert co_tenant_owner.peer_hunk_runs(repo, PEER, exclude_run_id=WAITER) == (OWNER,)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


def test_withholding_halt_older_than_the_path_dirt_is_never_the_owner(repo) -> None:
    peer_file = repo / PEER
    peer_file.parent.mkdir(parents=True)
    peer_file.write_text("x", encoding="utf-8")
    _halt_bound(repo, OWNER)
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER)["state"] is None
    old = time.time_ns() + 10**10
    os.utime(peer_file, ns=(old, old))
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}


def test_absent_proceeded_without_changes_nothing(repo) -> None:
    _live(repo, OWNER)
    stage_wait.park(repo, WAITER, [OWNER], [PEER])
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER, include_waiting=True)["run_id"] == OWNER


LATER_SUCCESSOR = f"warp-x-bbbbbb-{_day(1)}T110000-abcdef"


def _git(root: Path, *args: str) -> str:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _hand_landed_successor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, commit_work: bool = True) -> Path:
    """A real repo: STRANDED staged with no halt record; SUCCESSOR run-stage `halted`, its manifest declaring a.txt,
    which changed after the base. `commit_work` False leaves that change uncommitted."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "gitrepo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a0", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "a.txt").write_text("a1", encoding="utf-8")
    if commit_work:
        _git(root, "commit", "-q", "-am", "work")
    _declare(root, STRANDED, ("coordinator_core/ops/dispatch_emit",), paths=(PEER,))
    _stage(root, STRANDED, "staged")
    _stage(root, LATER_SUCCESSOR, "halted")
    manifest = {"review_declared_paths": ["a.txt"], "head_sha": base}
    (root / "state" / "warp" / LATER_SUCCESSOR / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_stranded_run_with_a_hand_landed_halted_successor_is_no_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _hand_landed_successor(tmp_path, monkeypatch)
    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.resolve(root, WAITER, _exc())["cause"] == "co_tenant_dependency"


def test_stranded_run_with_a_halted_successor_whose_work_is_uncommitted_is_never_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _hand_landed_successor(tmp_path, monkeypatch, commit_work=False)
    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.work_landed_at_head(root, LATER_SUCCESSOR) is False


def test_stranded_run_with_a_halted_successor_that_changed_nothing_is_never_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _hand_landed_successor(tmp_path, monkeypatch)
    manifest = root / "state" / "warp" / LATER_SUCCESSOR / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["head_sha"] = _git(root, "rev-parse", "HEAD")
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER) == {"run_id": None, "state": None}
    assert co_tenant_owner.work_landed_at_head(root, LATER_SUCCESSOR) is False


def _own_record(repo: Path, run_id: str, name: str, payload: dict, sizing: str = SIZING) -> None:
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    (rd / name).write_text(json.dumps(payload), encoding="utf-8")


def test_a_path_in_the_runs_own_evicted_set_is_own_even_beside_a_live_peer_holder(repo) -> None:
    _own_record(repo, WAITER, "evicted.json", {PEER: {"blob": "b" * 40, "head": "a" * 40}})
    _live(repo, OWNER, sizing="state/sizings/2026-11/y-bbbbbb.yaml")
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == co_tenant_owner.CAUSE_OWN_DELTA and out["owner"] is None and out["own_run"] == WAITER
    assert stage_wait.read(repo, WAITER) is None


def test_a_path_in_a_refire_predecessors_evicted_set_is_own(repo) -> None:
    _own_record(repo, WAITER, "evicted.json", {})
    pred = f"ask-{_day(4)}T090000-aaaaaa"
    _own_record(repo, pred, "evicted.json", {PEER: {"blob": "b" * 40, "head": None}})
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == co_tenant_owner.CAUSE_OWN_DELTA and out["own_run"] == pred


def _own_evicted_in_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worktree_text: str) -> Path:
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "gitrepo"
    (root / Path(PEER).parent).mkdir(parents=True)
    _git(root, "init", "-q")
    (root / PEER).write_text("HEAD = 1\n", encoding="utf-8", newline="\n")
    _git(root, "add", PEER)
    _git(root, "commit", "-q", "-m", "base")
    own = blob_sha(b"OWN = 1\n")
    _own_record(root, WAITER, "evicted.json", {PEER: {"blob": own, "head": own}})
    (root / PEER).write_text(worktree_text, encoding="utf-8", newline="\n")
    return root


def test_an_evicted_own_path_reset_to_head_is_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _own_evicted_in_git(tmp_path, monkeypatch, "HEAD = 1\n")

    assert co_tenant_owner.resolve(root, WAITER, _exc())["cause"] == co_tenant_owner.CAUSE_OWN_DELTA


def test_an_evicted_own_path_a_foreign_run_rewrote_since_is_not_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _own_evicted_in_git(tmp_path, monkeypatch, "FOREIGN = 1\n")

    assert co_tenant_owner.resolve(root, WAITER, _exc())["cause"] == "co_tenant_dependency"


def test_an_evicted_own_path_whose_head_cannot_be_read_is_not_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state

    root = _own_evicted_in_git(tmp_path, monkeypatch, "HEAD = 1\n")
    assert co_tenant_owner.resolve(root, WAITER, _exc())["cause"] == co_tenant_owner.CAUSE_OWN_DELTA

    def unreadable(*_a, **_k):
        raise OSError("head unreadable")

    monkeypatch.setattr(git_state, "head_blobs", unreadable)

    assert co_tenant_owner.resolve(root, WAITER, _exc())["cause"] != co_tenant_owner.CAUSE_OWN_DELTA


def test_a_path_in_no_own_set_still_resolves_to_the_typed_foreign_cause(repo) -> None:
    _own_record(repo, WAITER, "evicted.json", {"other/file.py": {"blob": "b" * 40, "head": None}})
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None


HELPER = "tests/helpers.py"
FOREIGN_TEST = "tests/test_foreign.py"


def _helper_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, helper_at_head: bool) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "helperrepo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "seed.txt").write_text("s", encoding="utf-8")
    if helper_at_head:
        (root / "tests").mkdir()
        (root / HELPER).write_text("A = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "tests").mkdir(exist_ok=True)
    (root / HELPER).write_text("A = 1\nB = 2\n", encoding="utf-8")
    return root


def _helper_exc(peer: str = HELPER, importer: str = "tests/test_mine.py"):
    return SimpleNamespace(importer=importer, peer=peer, symbol="B", module="tests.helpers", missing="symbol")


def test_foreign_uncommitted_test_helper_present_at_head_collects_at_head_and_never_parks(tmp_path, monkeypatch) -> None:
    root = _helper_repo(tmp_path, monkeypatch, helper_at_head=True)
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    _live(root, OWNER, footprint=(HELPER,))
    out = co_tenant_owner.resolve(root, WAITER, _helper_exc())
    assert out["cause"] == co_tenant_owner.CAUSE_COLLECT_AT_HEAD and out["owner"] == OWNER and out["collect"] == HELPER
    assert "parked" not in out
    assert stage_wait.read(root, WAITER) is None


def test_foreign_uncommitted_test_helper_absent_at_head_excludes_the_foreign_importing_test(tmp_path, monkeypatch) -> None:
    root = _helper_repo(tmp_path, monkeypatch, helper_at_head=False)
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    _live(root, OWNER, footprint=(HELPER, FOREIGN_TEST))
    out = co_tenant_owner.resolve(root, WAITER, _helper_exc(importer=FOREIGN_TEST))
    assert out["cause"] == co_tenant_owner.CAUSE_EXCLUDE_IMPORTER and out["exclude"] == [FOREIGN_TEST]
    assert stage_wait.read(root, WAITER) is None


def test_test_helper_absent_at_head_with_an_own_importer_still_parks(tmp_path, monkeypatch) -> None:
    root = _helper_repo(tmp_path, monkeypatch, helper_at_head=False)
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    _live(root, OWNER, footprint=(HELPER,))
    out = co_tenant_owner.resolve(root, WAITER, _helper_exc())
    assert out["parked"] == "co-tenant-wait" and out["owner"] == OWNER


def test_non_test_foreign_path_at_head_still_parks(tmp_path, monkeypatch) -> None:
    root = _helper_repo(tmp_path, monkeypatch, helper_at_head=True)
    (root / "lib.py").write_text("x = 1\n", encoding="utf-8")
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess")
    _live(root, OWNER, footprint=("lib.py",))
    out = co_tenant_owner.resolve(root, WAITER, _helper_exc(peer="lib.py"))
    assert out["parked"] == "co-tenant-wait"


def test_is_test_helper_names_tests_dirs_conftest_and_test_files_only() -> None:
    for path in ("tests/helpers.py", "pkg/tests/util.py", "pkg/conftest.py", "pkg/test_a.py", "pkg/a_test.py"):
        assert co_tenant_owner._is_test_helper(path), path
    for path in ("pkg/lib.py", "pkg/contest.py", "lib.py"):
        assert not co_tenant_owner._is_test_helper(path), path


def test_test_helper_with_no_live_owner_keeps_the_typed_cause(tmp_path, monkeypatch) -> None:
    root = _helper_repo(tmp_path, monkeypatch, helper_at_head=True)
    out = co_tenant_owner.resolve(root, WAITER, _helper_exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None


def test_a_waiter_never_parks_behind_a_halted_owner_that_keeps_its_launcher_escrow(repo) -> None:
    _live(repo, OWNER)
    _halt(repo, OWNER)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert "parked" not in out and out["cause"] == "co_tenant_dependency"
    assert stage_wait.read(repo, WAITER) is None


def test_park_behind_refuses_any_halted_owner_and_parks_a_live_one(repo, monkeypatch) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    _live(repo, OWNER)
    monkeypatch.setattr(co_tenant_owner, "_launcherless_halted", lambda *_a: False)
    _halt(repo, OWNER)
    assert co_tenant_owner._park_behind(repo, WAITER, OWNER, _exc()) is False
    assert stage_wait.read(repo, WAITER) is None
    (repo / "state" / "warp" / OWNER / "halted.json").unlink()
    assert co_tenant_owner._park_behind(repo, WAITER, OWNER, _exc()) is True


DEAD_PID = 2147480000


def _held(repo: Path, run_id: str, *, pid=None, session=None) -> None:
    """A token-held run with no halt marker: a full mint when `pid` is given, else a marker mint (no launcher_pid)."""
    if pid is not None:
        run_token.mint(repo, run_id, "s.mjs", session_id=session, launcher_pid=pid)
    else:
        run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=session)


def _pid_alive(monkeypatch: pytest.MonkeyPatch, alive: bool) -> None:
    from coordinator_core.session import core

    monkeypatch.setattr(core, "pid_alive", lambda _pid: alive)


def test_producers_dead_true_for_held_token_with_gone_launcher_and_no_marker(repo, monkeypatch) -> None:
    _pid_alive(monkeypatch, False)
    _held(repo, OWNER, pid=DEAD_PID, session="s-1")
    assert co_tenant_owner.holder_liveness(repo, OWNER, fresh=True) == co_tenant_owner.LIVE
    assert co_tenant_owner.producers_dead(repo, OWNER) is True


def test_producers_dead_false_for_a_live_launcher_pid(repo, monkeypatch) -> None:
    _pid_alive(monkeypatch, True)
    _held(repo, OWNER, pid=DEAD_PID, session="s-1")
    assert co_tenant_owner.producers_dead(repo, OWNER) is False


def test_producers_dead_false_when_a_workflow_is_executing(repo, monkeypatch) -> None:
    _pid_alive(monkeypatch, False)
    _held(repo, OWNER, pid=DEAD_PID, session="s-1")
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda *_a: True)
    assert co_tenant_owner.producers_dead(repo, OWNER) is False


def test_producers_dead_false_on_a_recent_heartbeat(repo, monkeypatch) -> None:
    _pid_alive(monkeypatch, False)
    _held(repo, OWNER, pid=DEAD_PID, session="s-1")
    monkeypatch.setattr(co_tenant_owner, "_recent_heartbeat", lambda *_a: True)
    assert co_tenant_owner.producers_dead(repo, OWNER) is False


def test_producers_dead_false_with_no_recorded_pid_and_no_session(repo) -> None:
    _held(repo, OWNER)
    assert co_tenant_owner.producers_dead(repo, OWNER) is False


def test_producers_dead_uses_the_owner_session_when_no_launcher_pid(repo, monkeypatch) -> None:
    from coordinator_core import warp_live

    _held(repo, OWNER, session="s-1")
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *_a: True)
    assert co_tenant_owner.producers_dead(repo, OWNER) is True
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *_a: False)
    assert co_tenant_owner.producers_dead(repo, OWNER) is False


def test_producers_dead_false_for_an_absent_or_unreadable_record(repo, monkeypatch) -> None:
    assert co_tenant_owner.producers_dead(repo, OWNER) is False
    _held(repo, OWNER, session="s-1")

    def boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(run_token, "_read_rec", boom)
    assert co_tenant_owner.producers_dead(repo, OWNER) is False
