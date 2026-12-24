"""An unlanded-ask quiet-run recovery mints one run per sizing, retires its leftover shells, and never fires a live sizing twice."""

from __future__ import annotations

import io
import json
import os
import time
from contextlib import redirect_stdout

import pytest

from coordinator_core.ask_spool import drain, minted_shells, record
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PREDECESSOR = "ask-20261104T090000-bbbbbb"
_SIZING = "state/sizings/2026-12/2026-12-03-x.yaml"
_OTHER_SIZING = "state/sizings/2026-12/2026-12-04-y.yaml"
_OWNER = "sess-owner"
_STEP = 7 * 24 * 3600.0
_ATTEMPTS = 5


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _recovery_entry(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle

    root = write_checkout_head(tmp_path.resolve())
    shelved = root / "archive" / "sizings" / "2026-12" / "2026-12-03-x.yaml"
    shelved.parent.mkdir(parents=True)
    shelved.write_text("deliverable_id: delivery\n", encoding="utf-8")
    monkeypatch.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(blocker_check.CLEARED, {"sha": "a" * 40}))
    real_read = run_token._read_rec
    monkeypatch.setattr(
        run_token, "_read_rec",
        lambda r, run_id, **kw: {"run_id": run_id, "session_id": _OWNER} if run_id == _PREDECESSOR else real_read(r, run_id, **kw),
    )
    event = {"repo": str(root), "delivery_id": "delivery",
             "clearing_witness": {"kind": "run_landed", "ref": _PREDECESSOR, "sha": "a" * 40}}
    assert pending_oracle.spool_refire(root, _PREDECESSOR, _SIZING, 5, prior=4, recovery_event=event, source="pending-oracle")
    (sid,) = [n[: -len(record.PENDING_SUFFIX)] for n in os.listdir(record.spool_dir(str(root))) if n.endswith(record.PENDING_SUFFIX)]
    return root, sid


def _shell(root, run_id, sizing=_SIZING, *, at):
    """A minted ask record dir with no run dir, bound to `sizing`, last touched at `at`."""
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, "minted", session_id=_OWNER)
    if sizing:
        (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    os.utime(rd, (at, at))
    return run_id


def _ask_id(n):
    return f"ask-20261213T10{n:04d}-{n:06x}"


class MintingEngine:
    """Stands in for the submit hook: every call mints a fresh dirless `ask-*` shell of the recovery sizing."""

    def __init__(self, root, clock):
        self.root, self.clock, self.calls = root, clock, 0

    def __call__(self, payload):
        self.calls += 1
        run_id = _shell(self.root, _ask_id(self.calls), at=self.clock[0])
        return {"hookSpecificOutput": {
            "permissionDecision": "allow",
            "updatedInput": {"scriptPath": "x"},
            "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
        }}


class CountingFire:
    def __init__(self):
        self.calls: list = []

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        return {"fire_id": f"fire-{len(self.calls)}", "state": "running", "execution_started": True}


def _record_dirs(root):
    base = root / RECORD_DIR_ROOT
    return sorted(p.name for p in base.iterdir() if p.name.startswith("ask-")) if base.is_dir() else []


def _open_shells(root, now):
    return [s["run_id"] for s in minted_shells.shells(root, sizing=_SIZING, now=now)]


def _closed(root, run_id):
    """True when `run_id` carries the drain's `minted_never_launched` halt marker."""
    path = root / RECORD_DIR_ROOT / run_id / "halted.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("halted") == drain.MINTED_NEVER_LAUNCHED
    except (OSError, ValueError):
        return False


def _tree(root):
    snap = {}
    for dirpath, _dirs, files in os.walk(root):
        if ".git" in dirpath.split(os.sep):
            continue
        for name in files:
            p = os.path.join(dirpath, name)
            snap[p] = (os.path.getsize(p), os.stat(p).st_mtime_ns)
    return snap


def test_n_quiet_recovery_attempts_leave_one_run_record_and_at_most_one_fire(tmp_path, monkeypatch):
    root, _sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    clock = [now]
    engine = MintingEngine(root, clock)
    fire = CountingFire()
    run_root = root / RUN_DIR_ROOT
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "defer-params-recovery.json").write_text(
        json.dumps({"preminted_run_id": _ask_id(1)}), encoding="utf-8",
    )

    def reemit(_root, params):
        assert params["preminted_run_id"] == _ask_id(1)
        return {"status": "emit_pending"}

    for attempt in range(_ATTEMPTS):
        clock[0] = now + attempt * _STEP
        counts = drain.run(str(root), evaluate=engine, now=clock[0], fire=fire, reemit=reemit)
        assert counts["failed"] == 1 and counts["withdrawn"] == 0

    assert len(fire.calls) <= 1
    open_ids = _open_shells(root, clock[0])
    assert len(open_ids) <= 1, f"leftover minted shells: {open_ids}"
    assert engine.calls == 1
    assert _record_dirs(root) == [_ask_id(1)]

    (run_root / _ask_id(1)).mkdir()
    (run_root / f"{_ask_id(1)}.workflow.mjs").write_text("// launcher\n", encoding="utf-8")
    for attempt in range(_ATTEMPTS, _ATTEMPTS + 2):
        clock[0] = now + attempt * _STEP
        drain.run(str(root), evaluate=engine, now=clock[0], fire=fire)

    assert fire.calls == [_ask_id(1)]
    assert engine.calls == 1
    assert _record_dirs(root) == [_ask_id(1)]


def test_recovery_waits_when_a_sizing_token_appears_after_the_launch_claim(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    run_id = _shell(root, _ask_id(1), at=now)
    path = record.entry_path(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "recovery_minted_run": run_id}, payload)
    (root / RUN_DIR_ROOT / run_id).mkdir(parents=True)
    script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    script.write_text("// launcher\n", encoding="utf-8")
    live = _ask_id(2)
    rewrite = drain._rewrite
    claims = []

    def claim_with_competitor(path, header, payload):
        rewrite(path, header, payload)
        if header.get("recovery_launch_claim") and not claims:
            token = run_token.mint(root, live, str(script), session_id="other-owner", sizing_rel=_SIZING)
            assert run_token.redeem(root, live, token, str(script))
            claims.append(token)

    monkeypatch.setattr(drain, "_rewrite", claim_with_competitor)
    fire = CountingFire()
    drain.run(str(root), now=now, fire=fire)

    minted_path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    header, _ = record.read_entry(minted_path)
    assert fire.calls == []
    assert header["recovery_wait"]["owner"] == live
    assert "recovery_launch_claim" not in header

    assert run_token.release(root, live, claims[0], str(script))
    run_token.discard(root, live, wake=False)
    monkeypatch.setattr(drain, "_rewrite", rewrite)
    drain.run(str(root), now=now + _STEP, fire=fire)
    assert fire.calls == [run_id]


def test_a_drain_retires_the_other_dirless_shells_and_leaves_the_live_run_untouched(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    live = "ask-20261213T100099-000099"
    path = record.entry_path(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "recovery_minted_run": live}, payload)
    old = [_shell(root, _ask_id(n), at=now - 100) for n in (1, 2, 3)]
    _shell(root, live, at=now - 100)
    (root / RUN_DIR_ROOT / live).mkdir(parents=True)
    run_token.mint(root, live, str(root / "scratch" / "x.workflow.mjs"), session_id=_OWNER, sizing_rel=_SIZING)
    token_before = [r for r in run_token.held_records(root) if r["run_id"] == live]
    assert token_before
    live_stage_before = (root / RECORD_DIR_ROOT / live / "run-stage.json").read_bytes()

    drain.run(str(root), evaluate=MintingEngine(root, [now]), now=now, fire=CountingFire())

    assert all(_closed(root, run_id) for run_id in old)
    assert _open_shells(root, now) == []
    assert (root / RECORD_DIR_ROOT / live / "run-stage.json").read_bytes() == live_stage_before
    assert not _closed(root, live) and not (root / RECORD_DIR_ROOT / live / "halted.json").exists()
    assert [r for r in run_token.held_records(root) if r["run_id"] == live] == token_before
    assert (root / RUN_DIR_ROOT / live).is_dir()


def test_retire_closes_every_other_shell_of_the_sizing_and_spares_the_kept_and_foreign_ones(tmp_path):
    root = tmp_path.resolve()
    now = time.time()
    keep = _shell(root, _ask_id(1), at=now - 10)
    others = [_shell(root, _ask_id(n), at=now - 10) for n in (2, 3)]
    foreign = _shell(root, _ask_id(4), _OTHER_SIZING, at=now - 10)
    unbound = _shell(root, _ask_id(5), None, at=now - 10)

    closed = minted_shells.retire(root, _SIZING, keep, now)

    assert sorted(closed) == sorted(others)
    assert all(_closed(root, run_id) for run_id in others)
    assert not any(_closed(root, run_id) for run_id in (keep, foreign, unbound))


def test_retire_without_a_kept_run_records_the_recovery_withdrawal(tmp_path):
    root = tmp_path.resolve()
    now = time.time()
    withdrawn = _shell(root, _ask_id(1), at=now - 10)
    foreign = _shell(root, _ask_id(2), _OTHER_SIZING, at=now - 10)

    assert minted_shells.retire(root, _SIZING, keep=None, now=now) == [withdrawn]
    marker = root / RECORD_DIR_ROOT / withdrawn / "halted.json"
    assert json.loads(marker.read_text(encoding="utf-8"))["reason"] == (
        f"{drain.MINTED_NEVER_LAUNCHED}: recovery entry withdrawn"
    )
    assert not _closed(root, foreign)


def test_retire_preserves_a_shell_when_token_ownership_is_unreadable(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    now = time.time()
    candidate = _shell(root, _ask_id(1), at=now - 10)

    def unreadable(_root, *, strict=False):
        assert strict
        raise OSError("token store unreadable")

    monkeypatch.setattr(run_token, "held_records", unreadable)

    assert minted_shells.retire(root, _SIZING, keep=None, now=now) == []
    assert not _closed(root, candidate)


def test_a_second_recovery_entry_for_a_live_sizing_is_held_neither_minted_nor_fired(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    live = "ask-20261213T100099-000099"
    (root / RUN_DIR_ROOT / live).mkdir(parents=True)
    run_token.mint(root, live, str(root / "scratch" / "x.workflow.mjs"), session_id="sess-other", sizing_rel=_SIZING)
    engine = MintingEngine(root, [now])
    fire = CountingFire()

    counts = drain.run(str(root), evaluate=engine, now=now, fire=fire)

    assert engine.calls == 0 and fire.calls == [] and counts["minted"] == 0
    assert os.path.exists(record.entry_path(str(root), sid, record.PENDING_SUFFIX))
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.PENDING_SUFFIX))
    assert header["recovery_wait"]["owner"] == live and "recovery_minted_run" not in header
    assert [r for r in _record_dirs(root) if r != live] == []


def test_a_live_run_of_another_sizing_does_not_hold_the_recovery_entry(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    other = "ask-20261213T100098-000098"
    (root / RUN_DIR_ROOT / other).mkdir(parents=True)
    run_token.mint(root, other, str(root / "scratch" / "y.workflow.mjs"), session_id="sess-other", sizing_rel=_OTHER_SIZING)
    engine = MintingEngine(root, [now])

    drain.run(str(root), evaluate=engine, now=now, fire=CountingFire())

    assert engine.calls >= 1
    pending = record.entry_path(str(root), sid, record.PENDING_SUFFIX)
    if os.path.exists(pending):
        assert "recovery_wait" not in record.read_entry(pending)[0]


@pytest.mark.parametrize("legacy", [False, True])
def test_an_unreadable_token_store_holds_the_recovery_entry_rather_than_firing(tmp_path, monkeypatch, legacy):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    candidate = _shell(root, _ask_id(50), at=now - 100)
    token_home = run_token.legacy_record_dir(root) if legacy else run_token._record_home(root)
    unreadable_dir = token_home / run_token._DIR
    unreadable_dir.mkdir(parents=True, exist_ok=True)  # a missing folder is empty, not unreadable
    scandir = os.scandir

    def unreadable(path):
        if path == unreadable_dir:
            raise PermissionError("token store unreadable")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", unreadable)
    engine = MintingEngine(root, [now])
    fire = CountingFire()

    assert minted_shells.retire(root, _SIZING, keep=None, now=now) == []
    assert not _closed(root, candidate)
    drain.run(str(root), evaluate=engine, now=now, fire=fire)

    assert engine.calls == 0 and fire.calls == []
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.PENDING_SUFFIX))
    assert header["recovery_wait"]["owner"] == drain.TOKEN_STORE_UNREADABLE


def test_a_stamp_pointing_at_a_halted_run_is_not_reused(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    now = time.time() + _STEP
    halted = _shell(root, _ask_id(50), at=now - 100)
    (root / RECORD_DIR_ROOT / halted / "halted.json").write_text(json.dumps({"halted": "x"}), encoding="utf-8")
    write_run_stage_at(root / RECORD_DIR_ROOT / halted, "halted", session_id=_OWNER)

    assert drain._reusable_minted_run(root, halted, set()) is None
    assert drain._reusable_minted_run(root, _shell(root, _ask_id(51), at=now), set()) == _ask_id(51)


@pytest.mark.parametrize("marker", [
    {"status": "halted", "halted": drain.MINTED_WITHOUT_DISPATCH}, {"status": "superseded", "halted": "x"},
])
def test_a_retired_mint_at_stage_minted_is_not_reused_under_its_id(tmp_path, monkeypatch, marker):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    retired = _shell(root, _ask_id(50), at=time.time() + _STEP - 100)
    (root / RECORD_DIR_ROOT / retired / "halted.json").write_text(json.dumps(marker), encoding="utf-8")

    assert drain._reusable_minted_run(root, retired, set()) is None


def test_the_minted_shells_cli_lists_the_shells_and_writes_nothing(tmp_path, capsys):
    root = tmp_path.resolve()
    now = time.time()
    ids = [_shell(root, _ask_id(n), at=now - 10) for n in (1, 2, 3)]
    _shell(root, _ask_id(9), _OTHER_SIZING, at=now - 10)
    before = _tree(root)

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert minted_shells.main(["--repo", str(root), "--sizing", _SIZING]) == 0

    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert sorted(l["run_id"] for l in lines) == sorted(ids)
    assert all(set(l) == {"run_id", "sizing", "age_s"} for l in lines)
    assert _tree(root) == before
    assert not any(_closed(root, i) for i in ids)
