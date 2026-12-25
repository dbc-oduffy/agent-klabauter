"""minted_parent: digest, retry reuse of a minted-not-started parent, orphan reap, explicit --reap."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from coordinator_core.ask_spool import notice
from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.ops.dispatch_emit import ask_fanout as fan
from coordinator_core.ops.dispatch_emit import halted_run, live_run_index, run_token
from coordinator_core.ops.dispatch_emit import minted_parent as mp
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_plan_phase_at, write_run_stage_at
from coordinator_core.ops.dispatch_emit.fan_launcher import launcher_rel
from coordinator_core.ops.warp_run_deliverable import ABANDONED_AT_MINTED, MINTED_STALE_SECONDS
from coordinator_core.session_baton import store
from pathlib import Path

pytestmark = pytest.mark.complete

SID = "sid-minted-parent"
NOW = 1_800_000_000.0
PARAMS = {"asks": [{"ask": f"job {i}", "writes": [f"d{i}"]} for i in range(3)], "session_id": SID}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "hub" / SID).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    assert PT.append_turn("split these jobs please, they are unrelated", session_id=SID)["ok"]
    return tmp_path


def _mint(repo, params=PARAMS, at=NOW):
    """A real fan-out plus the on-disk residue the hook leaves behind: launcher, per-run dirs and scripts."""
    out = fan.fanout(dict(params), repo)
    assert out["exit_code"] == 0, out
    entry = repo / mp.digest_rel(mp.asks_digest(params))
    entry.write_text(json.dumps({"parent_id": out["parent_id"], "minted_at": at}), encoding="utf-8")
    launcher = repo / launcher_rel(out["parent_id"])
    launcher.write_text("// launcher", encoding="utf-8")
    launcher.with_name(launcher.name + ".emitted.json").write_text("{}", encoding="utf-8")
    for run in out["runs"]:
        rid = run["run_id"]
        rdir = record_dir(repo, rid)
        rdir.mkdir(parents=True, exist_ok=True)
        write_run_stage_at(rdir, "minted")
        (repo / "scratch" / "warp" / rid).mkdir(parents=True, exist_ok=True)
        (repo / "scratch" / "warp" / rid / "ask.md").write_text("x", encoding="utf-8")
        script = repo / "scratch" / "warp" / f"{rid}.workflow.mjs"
        script.write_text("// run", encoding="utf-8")
        script.with_name(script.name + ".emitted.json").write_text("{}", encoding="utf-8")
        live_run_index.add(repo, rid, at)
    return out, entry


def _run_ids(out):
    return [r["run_id"] for r in out["runs"]]


def _residue(repo, out):
    launcher = repo / launcher_rel(out["parent_id"])
    paths = [launcher, launcher.with_name(launcher.name + ".emitted.json"), repo / "scratch" / "warp" / out["parent_id"]]
    for rid in _run_ids(out):
        script = repo / "scratch" / "warp" / f"{rid}.workflow.mjs"
        paths += [repo / "scratch" / "warp" / rid, script, script.with_name(script.name + ".emitted.json")]
    return paths


def _assert_closed(repo, out) -> None:
    """Every run record survives carrying the ABANDONED_AT_MINTED halt marker."""
    for rid in _run_ids(out):
        marker = halted_run._read(record_dir(repo, rid))
        assert marker is not None and marker["halted"] == ABANDONED_AT_MINTED and marker["status"] == "halted"


def test_digest_is_stable_for_the_same_submission_and_differs_by_content_session_sender_and_split() -> None:
    base = mp.asks_digest(PARAMS)
    assert mp.asks_digest({**PARAMS, "session_root": "/elsewhere"}) == base
    assert mp.asks_digest({**PARAMS, "session_id": "other"}) != base
    assert mp.asks_digest({**PARAMS, "sender": "em"}) != base
    assert mp.asks_digest({**PARAMS, "confirm_split": True}) != base
    assert mp.asks_digest({**PARAMS, "asks": PARAMS["asks"][:2]}) != base
    assert mp.digest_rel(base) == f"scratch/warp/ask-digest/{base}.json"


def test_fanout_indexes_the_parent_under_the_digest(repo) -> None:
    out = fan.fanout(dict(PARAMS), repo)
    entry = json.loads((repo / mp.digest_rel(mp.asks_digest(PARAMS))).read_text(encoding="utf-8"))
    assert entry["parent_id"] == out["parent_id"] and isinstance(entry["minted_at"], float)


def test_find_reusable_returns_the_minted_parent_with_its_launcher_and_ready_runs(repo) -> None:
    out, _ = _mint(repo)
    hit = mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60)
    assert hit is not None and hit.parent_id == out["parent_id"]
    assert hit.launcher == repo / launcher_rel(out["parent_id"])
    assert [r for r, _ in hit.ready] == _run_ids(out)


def test_find_reusable_refuses_an_unknown_digest_and_an_aged_entry(repo) -> None:
    _mint(repo)
    digest = mp.asks_digest(PARAMS)
    assert mp.find_reusable(repo, "0" * 64, NOW) is None
    assert mp.find_reusable(repo, digest, NOW + mp.REUSE_TTL_S) is None


def test_find_reusable_returns_a_launcherless_minted_parent_with_no_launcher(repo) -> None:
    out, _ = _mint(repo)
    (repo / launcher_rel(out["parent_id"])).unlink()
    hit = mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60)
    assert hit is not None and hit.parent_id == out["parent_id"] and hit.launcher is None
    assert [r for r, _ in hit.ready] == _run_ids(out)


def test_find_reusable_refuses_a_launcherless_parent_whose_run_started(repo) -> None:
    out, _ = _mint(repo)
    (repo / launcher_rel(out["parent_id"])).unlink()
    write_run_stage_at(record_dir(repo, _run_ids(out)[0]), "staged")
    assert mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60) is None


@pytest.mark.parametrize("how", ["staged", "halted", "live-token"])
def test_find_reusable_refuses_a_parent_any_of_whose_runs_started(repo, how) -> None:
    out, _ = _mint(repo)
    rid = _run_ids(out)[1]
    if how == "staged":
        write_run_stage_at(record_dir(repo, rid), "staged")
    elif how == "halted":
        halted_run.write_halt_marker(record_dir(repo, rid), halted="x", sizing_rel=None)
    else:
        run_token.mint(repo, rid, "ask.mjs")
    assert mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60) is None


def test_a_run_dir_without_a_stage_file_still_counts_as_minted(repo) -> None:
    out, _ = _mint(repo)
    (record_dir(repo, _run_ids(out)[0]) / "run-stage.json").unlink()
    assert mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60) is not None


def test_reap_orphans_deletes_an_aged_all_minted_parent_and_its_entry(repo) -> None:
    out, entry = _mint(repo)
    sizings = [repo / r["slice_sizing"] for r in json.loads(
        (repo / "scratch/warp" / out["parent_id"] / "parent.json").read_text(encoding="utf-8"))["runs"]]
    assert all(s.is_file() for s in sizings)
    assert mp.reap_orphans(repo, NOW + mp.REUSE_TTL_S + 1) == [out["parent_id"]]
    assert not entry.exists()
    assert all(s.is_file() for s in sizings)
    assert not any(p.exists() for p in _residue(repo, out))
    _assert_closed(repo, out)
    assert live_run_index.read(repo, 1000.0) == {}


def test_reuse_ttl_is_the_stale_minted_window() -> None:
    assert mp.REUSE_TTL_S == MINTED_STALE_SECONDS


def test_a_run_the_stale_minted_reaper_already_halted_counts_as_never_started_for_the_reap_only(repo) -> None:
    out, entry = _mint(repo)
    first = record_dir(repo, _run_ids(out)[0])
    halted_run.write_halt_marker(first, halted=ABANDONED_AT_MINTED, sizing_rel=None)
    assert mp.find_reusable(repo, mp.asks_digest(PARAMS), NOW + 60) is None
    assert mp.reap_orphans(repo, NOW + mp.REUSE_TTL_S + 1) == [out["parent_id"]]
    _assert_closed(repo, out)
    assert not any(p.exists() for p in _residue(repo, out))


def test_a_run_halted_for_another_reason_keeps_the_parent_out_of_the_reap(repo) -> None:
    out, _ = _mint(repo)
    halted_run.write_halt_marker(record_dir(repo, _run_ids(out)[0]), halted="x", sizing_rel=None)
    assert mp.reap_parent(repo, out["parent_id"]) is False
    assert (repo / launcher_rel(out["parent_id"])).is_file()


def test_reap_orphans_keeps_the_files_of_an_aged_parent_that_started_and_drops_its_entry(repo) -> None:
    out, entry = _mint(repo)
    write_run_stage_at(record_dir(repo, _run_ids(out)[0]), "staged")
    assert mp.reap_orphans(repo, NOW + mp.REUSE_TTL_S + 1) == []
    assert not entry.exists()
    assert (repo / "scratch/warp" / out["parent_id"] / "parent.json").is_file()
    assert all(record_dir(repo, r).is_dir() for r in _run_ids(out))
    assert all(halted_run._read(record_dir(repo, r)) is None for r in _run_ids(out))
    assert (repo / launcher_rel(out["parent_id"])).is_file()


def test_reap_orphans_leaves_a_fresh_entry_alone(repo) -> None:
    out, entry = _mint(repo)
    assert mp.reap_orphans(repo, NOW + 60) == []
    assert entry.is_file() and (repo / launcher_rel(out["parent_id"])).is_file()


def test_reap_orphans_handles_at_most_limit_entries_per_call(repo) -> None:
    for n in range(3):
        _mint(repo, {**PARAMS, "asks": [{"ask": f"batch {n}", "writes": [f"w{n}"]}]})
    later = NOW + mp.REUSE_TTL_S + 1
    assert len(mp.reap_orphans(repo, later, limit=2)) == 2
    assert len(os.listdir(repo / mp.DIGEST_DIR_REL)) == 1
    assert len(mp.reap_orphans(repo, later)) == 1


def test_reap_orphans_without_an_index_is_empty(repo) -> None:
    assert mp.reap_orphans(repo, NOW) == []


def test_reap_orphans_drops_an_unreadable_aged_entry(repo) -> None:
    index = repo / mp.DIGEST_DIR_REL
    index.mkdir(parents=True)
    bad = index / ("a" * 64 + ".json")
    bad.write_text("not json", encoding="utf-8")
    assert mp.reap_orphans(repo, os.stat(bad).st_mtime + mp.REUSE_TTL_S + 1) == []
    assert not bad.exists()


def test_reap_parent_deletes_only_paths_named_from_the_parent_record(repo) -> None:
    out, _ = _mint(repo)
    bystander = repo / "scratch" / "warp" / "ask-parent-20200101T000000-bbbbbb"
    bystander.mkdir(parents=True)
    (bystander / "parent.json").write_text("{}", encoding="utf-8")
    foreign = repo / "state" / "warp" / "ask-20200101T000000-cccccc"
    foreign.mkdir(parents=True)
    assert mp.reap_parent(repo, out["parent_id"]) is True
    assert bystander.is_dir() and foreign.is_dir()
    assert mp.reap_parent(repo, out["parent_id"]) is False


def test_reap_parent_refuses_a_started_parent_and_deletes_nothing(repo) -> None:
    out, _ = _mint(repo)
    write_run_stage_at(record_dir(repo, _run_ids(out)[2]), "staged")
    assert mp.reap_parent(repo, out["parent_id"]) is False
    assert (repo / launcher_rel(out["parent_id"])).is_file()
    assert all(record_dir(repo, r).is_dir() for r in _run_ids(out))


def test_reap_parent_refuses_an_unsafe_parent_id(repo) -> None:
    assert mp.reap_parent(repo, "../escape") is False


def test_cli_reap_of_an_all_minted_parent_deletes_it_and_exits_zero(repo, capsys: pytest.CaptureFixture[str]) -> None:
    out, entry = _mint(repo)
    assert mp.main(["--reap", out["parent_id"], "--root", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out) == {"parent_id": out["parent_id"], "reaped": True}
    assert not any(p.exists() for p in _residue(repo, out)) and not entry.exists()
    _assert_closed(repo, out)


def test_cli_reap_of_a_started_parent_names_the_run_and_keeps_the_files(repo, capsys: pytest.CaptureFixture[str]) -> None:
    out, entry = _mint(repo)
    started = _run_ids(out)[1]
    write_run_stage_at(record_dir(repo, started), "staged")
    assert mp.main(["--reap", out["parent_id"], "--root", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "parent_id": out["parent_id"], "reaped": False, "kept_because_started": started,
    }
    assert entry.is_file() and (repo / launcher_rel(out["parent_id"])).is_file()


def test_cli_reap_of_a_parent_minted_before_the_index_existed(repo, capsys: pytest.CaptureFixture[str]) -> None:
    out, entry = _mint(repo)
    entry.unlink()
    assert mp.main(["--reap", out["parent_id"], "--root", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["reaped"] is True
    assert not (repo / "scratch/warp" / out["parent_id"]).exists()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hook_mint(repo, run_id="ask-20261116T221417-cb5854", at=NOW, session=SID, token=True):
    """A run minted by the hook: no digest entry, no parent record, a live token and an emitted script."""
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rdir, "minted", now=_iso(at), session_id=session)
    script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// run", encoding="utf-8")
    if token:
        run_token.mint(repo, run_id, script.name)
    return run_id


def _notices(repo, session=SID) -> list[str]:
    return notice.advisory_text(str(repo), session).splitlines()


def test_a_hook_minted_run_gets_one_start_notice_naming_its_script_after_600s_and_none_after(repo) -> None:
    rid = _hook_mint(repo)
    mp.reap_orphans(repo, NOW + mp.UNSTARTED_NOTICE_SECONDS - 1)
    assert _notices(repo) == []
    mp.reap_orphans(repo, NOW + mp.UNSTARTED_NOTICE_SECONDS + 1)
    lines = _notices(repo)
    assert len(lines) == 1 and rid in lines[0] and f"{rid}.workflow.mjs" in lines[0] and "Workflow({scriptPath:" in lines[0]
    mp.reap_orphans(repo, NOW + mp.UNSTARTED_NOTICE_SECONDS + 60)
    assert _notices(repo) == []


def test_the_unstarted_notice_never_postpones_the_halt(repo) -> None:
    rid = _hook_mint(repo)
    before = json.loads((record_dir(repo, rid) / "run-stage.json").read_text(encoding="utf-8"))
    mp.reap_orphans(repo, NOW + mp.UNSTARTED_NOTICE_SECONDS + 1)
    after = json.loads((record_dir(repo, rid) / "run-stage.json").read_text(encoding="utf-8"))
    assert after["last_activity_at"] == before["last_activity_at"] and mp.NOTICED_FIELD in after
    assert {k: v for k, v in after.items() if k != mp.NOTICED_FIELD} == before


@pytest.mark.parametrize("how", ["plan-started", "staged", "halted", "no-session", "fresh"])
def test_a_run_that_is_not_an_unstarted_mint_is_never_noticed(repo, how) -> None:
    rid = _hook_mint(repo)
    rdir = record_dir(repo, rid)
    if how == "no-session":
        stage = json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))
        (rdir / "run-stage.json").write_text(json.dumps({**stage, "session_id": None}), encoding="utf-8")
    elif how == "plan-started":
        stamp_plan_phase_at(rdir, now=_iso(NOW + 5))
    elif how == "staged":
        write_run_stage_at(rdir, "staged")
    elif how == "halted":
        halted_run.write_halt_marker(rdir, halted="x", sizing_rel=None)
    when = NOW + 30 if how == "fresh" else NOW + mp.UNSTARTED_NOTICE_SECONDS + 1
    mp.reap_orphans(repo, when)
    assert _notices(repo) == []
    assert mp.NOTICED_FIELD not in json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))


def test_a_hook_minted_run_is_noticed_at_601s_halted_past_1800s_and_closed_by_the_next_pass(repo) -> None:
    rid = _hook_mint(repo)
    assert run_token.is_live(repo, rid)
    mp.reap_orphans(repo, NOW + 601)
    assert len(_notices(repo)) == 1
    mp.reap_orphans(repo, NOW + 700)
    assert _notices(repo) == []
    later = NOW + MINTED_STALE_SECONDS + 1
    halted_run.write_halt_marker(record_dir(repo, rid), halted=ABANDONED_AT_MINTED, sizing_rel=None)
    mp.reap_orphans(repo, later)
    marker = halted_run._read(record_dir(repo, rid))
    assert marker is not None and marker["status"] == "halted"
    child = record_dir(repo, "warp-resume-" + rid)
    child.mkdir(parents=True)
    (child / "run.json").write_text(json.dumps({"resumed_from": rid}), encoding="utf-8")
    mp.reap_orphans(repo, later)
    marker = halted_run._read(record_dir(repo, rid))
    assert marker is not None and marker["status"] == "closed"
    assert _notices(repo) == []


def test_unstarted_notices_per_pass_are_capped(repo) -> None:
    for n in range(mp.REAP_PER_CALL + 2):
        _hook_mint(repo, run_id=f"ask-20261116T221417-{n:06d}")
    mp.reap_orphans(repo, NOW + 601)
    assert len(_notices(repo)) == mp.REAP_PER_CALL
    mp.reap_orphans(repo, NOW + 602)
    assert len(_notices(repo)) == 2


def _unstarted_run(repo, rid="ask-20261116T000000-aaaaaa"):
    rdir = record_dir(repo, rid)
    rdir.mkdir(parents=True, exist_ok=True)
    started = datetime.fromtimestamp(NOW - mp.UNSTARTED_NOTICE_SECONDS - 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (rdir / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "started_at": started, "session_id": SID}), encoding="utf-8"
    )
    return rid, rdir


def test_notice_unstarted_marks_once_after_a_delivered_notice(repo, monkeypatch):
    rid, rdir = _unstarted_run(repo)
    sent = []
    monkeypatch.setattr(notice, "append_unstarted_notice", lambda *a: sent.append(a) or True)
    assert mp.notice_unstarted(repo, NOW) == [rid]
    assert mp.notice_unstarted(repo, NOW + 1) == []
    assert len(sent) == 1
    assert mp.NOTICED_FIELD in json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))


def test_notice_unstarted_leaves_no_marker_when_the_notice_fails(repo, monkeypatch):
    rid, rdir = _unstarted_run(repo)
    monkeypatch.setattr(notice, "append_unstarted_notice", lambda *a: False)
    assert mp.notice_unstarted(repo, NOW) == []
    assert mp.NOTICED_FIELD not in json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))


def _keep_list(repo, body):
    path = repo / ".coordinator-local" / "kept-runs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.mark.parametrize("body", ["listed", "{broken"])
def test_a_keep_listed_run_keeps_its_parents_files_and_writes_no_marker(repo, body) -> None:
    out, entry = _mint(repo)
    _keep_list(repo, body if body != "listed" else json.dumps({"runs": [_run_ids(out)[0]]}))
    before = {p: p.read_bytes() for p in (repo / "scratch").rglob("*") if p.is_file()}
    assert mp.reap_orphans(repo, NOW + mp.REUSE_TTL_S + 1) == []
    assert mp.reap_parent(repo, out["parent_id"]) is False
    assert {p: p.read_bytes() for p in before} == before and entry.is_file()
    assert all(halted_run._read(record_dir(repo, r)) is None for r in _run_ids(out))


def test_an_unlisted_parent_is_reaped_beside_a_keep_list_naming_another_run(repo) -> None:
    out, _ = _mint(repo)
    _keep_list(repo, json.dumps({"runs": ["ask-nobody"]}))
    assert mp.reap_parent(repo, out["parent_id"]) is True
    assert not any(p.exists() for p in _residue(repo, out))
