"""minted_bound: cause classification from positive witnesses, idle-tick bound enforcement, dead-submitter adoption."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, minted_bound, record
from coordinator_core.ask_spool.tests.test_drain import Engine, _spool
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, read_run_stage, write_run_stage
from coordinator_core.session import host_session_registry

LATE = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 60


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: False)
    monkeypatch.setattr(host_session_registry, "terminal_receipt_dead", lambda sid, directory=None, **kw: False)
    minted_bound._LAST_TICK.clear()


def _minted(root):
    sid = _spool(root)
    drain.run(str(root), evaluate=Engine(root))
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    header, _ = record.read_entry(path)
    write_run_stage(root, header["run_id"], "minted")
    return sid, header["run_id"], header


def _marker(root, run_id):
    path = root / RECORD_DIR_ROOT / run_id / "halted.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _run_dir_with_content(root, run_id):
    (root / RUN_DIR_ROOT / run_id / "agents").mkdir(parents=True, exist_ok=True)


def test_session_dead_on_host_gone(tmp_path, monkeypatch):
    _, run_id, _ = _minted(tmp_path)
    _run_dir_with_content(tmp_path, run_id)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: sid == "sess-x")
    cause, witness = minted_bound.classify_cause(tmp_path, run_id, {"session_id": "sess-x"}, engine_boot_epoch=None)
    assert cause == "session_dead" and "sess-x" in witness
    cause, _ = minted_bound.classify_cause(tmp_path, run_id, {"session_id": "sess-alive"}, engine_boot_epoch=None)
    assert cause != "session_dead"


def test_session_dead_on_terminal_receipt(tmp_path, monkeypatch):
    _, run_id, _ = _minted(tmp_path)
    monkeypatch.setattr(host_session_registry, "terminal_receipt_dead", lambda sid, directory=None, **kw: True)
    assert minted_bound.classify_cause(tmp_path, run_id, {"session_id": "s"}, engine_boot_epoch=None)[0] == "session_dead"


def test_engine_restart_when_engine_fired_run_predates_boot(tmp_path):
    _, run_id, header = _minted(tmp_path)
    _run_dir_with_content(tmp_path, run_id)
    stage = {"session_id": "s", "last_activity_at": "2026-12-04T10:00:00Z"}
    boot = time.mktime(time.strptime("2026-12-04T11:00:00", "%Y-%m-%dT%H:%M:%S")) + 86400
    fired = {**header, "minted_here": True}
    cause, _ = minted_bound.classify_cause(tmp_path, run_id, stage, engine_boot_epoch=boot, header=fired)
    assert cause == "engine_restart"


def test_engine_restart_never_when_boot_epoch_unknown(tmp_path):
    _, run_id, header = _minted(tmp_path)
    _run_dir_with_content(tmp_path, run_id)
    stage = {"session_id": "s", "last_activity_at": "2026-12-04T10:00:00Z"}
    cause, witness = minted_bound.classify_cause(tmp_path, run_id, stage, engine_boot_epoch=None, header={**header, "minted_here": True})
    assert cause == "no_witness" and "boot epoch not known" in witness


def test_engine_restart_not_named_for_a_run_active_since_boot(tmp_path):
    _, run_id, header = _minted(tmp_path)
    _run_dir_with_content(tmp_path, run_id)
    stage = {"session_id": "s", "last_activity_at": "2026-12-04T10:00:00Z"}
    cause, _ = minted_bound.classify_cause(tmp_path, run_id, stage, engine_boot_epoch=1.0, header={**header, "minted_here": True})
    assert cause == "no_witness"


def test_launcher_absent_with_no_fire_record_and_no_run_dir(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    cause, _ = minted_bound.classify_cause(tmp_path, run_id, {"session_id": "s"}, engine_boot_epoch=None)
    assert cause == "launcher_absent"


def test_no_witness_lists_what_was_checked(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    _run_dir_with_content(tmp_path, run_id)
    cause, witness = minted_bound.classify_cause(tmp_path, run_id, {"session_id": "s"}, engine_boot_epoch=None)
    assert cause == "no_witness" and "checked" in witness and "session" in witness


def test_idle_tick_over_a_fixture_tree_halts_with_no_spawn(tmp_path, monkeypatch):
    _, run_id, _ = _minted(tmp_path)
    boom = pytest.fail
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: boom("on_idle_tick spawned a process"))
    now = time.time() + LATE
    assert minted_bound.on_idle_tick([tmp_path], now=now) is True
    marker = _marker(tmp_path, run_id)
    assert marker is not None and marker["halted"] == drain.MINTED_WITHOUT_DISPATCH


def test_idle_tick_leaves_a_run_inside_the_bound(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    minted_bound.on_idle_tick([tmp_path], now=time.time() + 10)
    assert _marker(tmp_path, run_id) is None


def test_idle_tick_runs_each_repo_at_most_once_per_interval(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    t0 = time.time()
    assert minted_bound.on_idle_tick([tmp_path], now=t0) is True
    assert minted_bound.on_idle_tick([tmp_path], now=t0 + 1) is False
    assert minted_bound.on_idle_tick([tmp_path], now=t0 + LATE) is True
    assert _marker(tmp_path, run_id) is not None


def test_idle_tick_with_a_boot_epoch_runs_the_real_sweeps_and_halts_a_past_deadline_entry(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    assert minted_bound.on_idle_tick([tmp_path], now=time.time() + LATE, engine_boot_epoch=1234.5) is True
    marker = _marker(tmp_path, run_id)
    assert marker is not None and marker["halted"] == drain.MINTED_WITHOUT_DISPATCH


def test_run_sweeps_calls_both_real_sweeps_without_a_type_error(tmp_path):
    _, run_id, _ = _minted(tmp_path)
    minted_bound._run_sweeps(str(tmp_path), time.time() + LATE)
    assert _marker(tmp_path, run_id)["halted"] == drain.MINTED_WITHOUT_DISPATCH
    minted_bound._run_sweeps(str(tmp_path), time.time() + LATE)


def test_idle_tick_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(minted_bound, "_run_sweeps", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert minted_bound.on_idle_tick([tmp_path], now=time.time()) is False
    assert minted_bound.on_idle_tick(None, now=time.time()) is False


def test_adopt_owes_a_fire_for_a_never_started_run_and_is_idempotent(tmp_path):
    sid, run_id, header = _minted(tmp_path)
    script = tmp_path / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// wf", encoding="utf-8")
    stage = read_run_stage(tmp_path, run_id)
    assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, header, time.time()) == "adopted"
    assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, None, time.time()) == "adopted"
    assert sid in drain._owed_fires(str(tmp_path))
    stamped, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert stamped["minted_here"] is True


def test_surface_when_the_script_is_absent_or_the_run_is_in_flight(tmp_path, monkeypatch):
    sid, run_id, header = _minted(tmp_path)
    monkeypatch.setattr(drain, "_gem_session", lambda: "gem-1")
    stage = read_run_stage(tmp_path, run_id)
    assert minted_bound.adopt_or_surface(tmp_path, run_id, stage, header, time.time()) == "surfaced"
    assert sid not in drain._owed_fires(str(tmp_path))
    notices = tmp_path / ".coordinator-local" / "ask-spool" / "notices" / "gem-1.jsonl"
    assert json.loads(notices.read_text().splitlines()[-1])["action"] == "surfaced"
    script = tmp_path / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// wf", encoding="utf-8")
    assert minted_bound.adopt_or_surface(tmp_path, run_id, {**stage, "plan_started_at": "2026-12-04T00:00:00Z"}, header, time.time()) == "surfaced"
    assert sid not in drain._owed_fires(str(tmp_path))


def test_cli_dry_run_prints_classification_and_writes_nothing(tmp_path, capsys):
    _, run_id, _ = _minted(tmp_path)
    run_stage = tmp_path / RECORD_DIR_ROOT / run_id / "run-stage.json"
    stage = json.loads(run_stage.read_text(encoding="utf-8"))
    stage["started_at"] = stage["last_activity_at"] = "2020-01-01T00:00:00Z"
    run_stage.write_text(json.dumps(stage), encoding="utf-8")
    old = time.time() - LATE
    for base in (tmp_path / RECORD_DIR_ROOT / run_id, tmp_path / RUN_DIR_ROOT / run_id):
        for path in [base, *base.rglob("*")]:
            if path.name != "run-stage.json":
                os.utime(path, (old, old))
    os.utime(tmp_path / RECORD_DIR_ROOT / run_id / "run-stage.json", (old, old))
    assert minted_bound.main(["--root", str(tmp_path), "--dry-run"]) == 0
    rows = json.loads(capsys.readouterr().out)
    (row,) = [r for r in rows if r["run_id"] == run_id]
    assert row["cause"] in minted_bound.CAUSES and row["action"] in {"fired", "halted", "adopted", "surfaced"}
    assert _marker(tmp_path, run_id) is None


def _crowded_tree(root, crowd=520, stale=4):
    """`crowd` ended runs inside the sweep window plus `stale` silent minted runs, all with directory mtimes past the bound."""
    old = time.time() - LATE
    for i in range(crowd):
        run_id = f"ask-20261201T0000{i // 100:02d}-{i:06x}"
        write_run_stage(root, run_id, "landed")
        (root / RUN_DIR_ROOT / run_id).mkdir(parents=True, exist_ok=True)
    silent = []
    for i in range(stale):
        run_id = f"ask-20261202T000000-{i:06x}"
        write_run_stage(root, run_id, "minted")
        run_stage = root / RECORD_DIR_ROOT / run_id / "run-stage.json"
        stage = json.loads(run_stage.read_text(encoding="utf-8"))
        stage["started_at"] = stage["last_activity_at"] = "2020-01-01T00:00:00Z"
        run_stage.write_text(json.dumps(stage), encoding="utf-8")
        silent.append(run_id)
    for base in (root / RECORD_DIR_ROOT, root / RUN_DIR_ROOT):
        for child in base.iterdir():
            for path in [child, *child.rglob("*")]:
                os.utime(path, (old, old))
    return silent


def test_classify_tree_and_one_idle_tick_stay_under_500ms_with_no_spawn_over_500_run_dirs(tmp_path, monkeypatch):
    silent = _crowded_tree(tmp_path)
    assert len(list((tmp_path / RECORD_DIR_ROOT).iterdir())) >= 500
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("the idle-tick read pass spawned a process"))
    now = time.time()
    started = time.process_time()
    rows = minted_bound.classify_tree(tmp_path, now)
    assert time.process_time() - started < 0.5
    assert sorted(r["run_id"] for r in rows) == sorted(silent)
    started = time.process_time()
    assert minted_bound.on_idle_tick([tmp_path], now=now) is True
    assert time.process_time() - started < 0.5


def test_run_listing_is_read_once_per_tick_and_restored_after(tmp_path):
    from coordinator_core.ops import warp_run_deliverable as wrd

    real = wrd._recent_dir_names
    base = tmp_path / RECORD_DIR_ROOT
    (base / "a").mkdir(parents=True)
    calls = []

    def counting(path, now, bound):
        calls.append(now)
        return real(path, now, bound)

    wrd._recent_dir_names = counting
    try:
        instant = time.time()
        with minted_bound._one_listing_per_tick():
            first = [wrd._recent_dir_names(base, instant, 600.0) for _ in range(3)]
            wrd._recent_dir_names(base, instant + 1, 600.0)
        assert first == [{"a"}] * 3
        assert calls == [instant, instant + 1]
        assert wrd._recent_dir_names is counting
    finally:
        wrd._recent_dir_names = real
