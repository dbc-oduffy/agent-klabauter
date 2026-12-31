"""A ``met_by`` credit's evidence must not predate its commit, and its re-run target must still be present."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SOLO = "warp-2026-11-30-dates-20261130T000000-abcdef"
PASS = {"command": "python probe_ok.py", "observed": "ok"}


def _git(repo: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _commit(repo: Path, name: str, text: str | None = None) -> str:
    (repo / name).write_text(name if text is None else text, encoding="utf-8")
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _iso(epoch: float, offset_hours: float = 0.0, z: bool = False) -> str:
    stamp = datetime.fromtimestamp(epoch, timezone(timedelta(hours=offset_hours))).isoformat()
    return stamp[:-6] + "Z" if z else stamp


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)


@pytest.fixture
def halted(tmp_path):
    """A repo with a probe, the halt commit (blocking R1), then a text commit; returns its committer epoch."""
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "before")
    _commit(tmp_path, "probe_ok.py", "print('ok')\n")
    marker = tmp_path / "state" / "warp" / SOLO / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({"status": "halted", "halted": "ledger-check", "sizing_rel": None, "blocking": ["R1"]}), encoding="utf-8",
    )
    _git(tmp_path, "add", "--", "state")
    _git(tmp_path, "commit", "-q", "-m", "halt")
    text = _commit(tmp_path, "after.txt")
    epoch = int(_git(tmp_path, "show", "-s", "--format=%ct", text))
    return tmp_path, marker, text, epoch


def _call(root, **params):
    return op._handler({"run_id": SOLO, **params}, root)


def _record(marker: Path) -> dict:
    return json.loads(marker.read_text(encoding="utf-8"))


def _entry(sha: str, recorded_at: object) -> dict:
    return {"sha": sha, **PASS, "recorded_at": recorded_at}


def test_evidence_one_second_before_the_commit_credits_nothing(halted):
    root, marker, text, epoch = halted
    out = _call(root, sha=text, met_by={"R1": _entry(text, _iso(epoch - 1))})
    assert not out["ok"]
    reason = out["met_by_unwired"]["R1"]
    assert reason.startswith(op.EVIDENCE_BEFORE_COMMIT) and _iso(epoch - 1, z=True)[:19] in reason
    assert op._iso_utc(epoch) in reason
    assert _record(marker)["status"] == "halted"


@pytest.mark.parametrize("fraction", [".0", ".000001", ".999999"])
def test_evidence_in_the_commit_second_credits_with_fractional_seconds(halted, fraction):
    root, marker, text, epoch = halted
    stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + fraction + "+00:00"
    out = _call(root, sha=text, met_by={"R1": _entry(text, stamp)})
    assert out["ok"], out
    assert out["met_by_wired"]["R1"]["recorded_at"] == op._iso_utc(epoch)


def test_evidence_after_the_commit_credits_and_is_stored(halted):
    root, marker, text, epoch = halted
    out = _call(root, sha=text, met_by={"R1": _entry(text, _iso(epoch + 5, z=True))})
    assert out["ok"], out
    assert out["met_by_wired"]["R1"] == {"command": PASS["command"], "output": "ok", "recorded_at": op._iso_utc(epoch + 5)}
    assert _record(marker)["met_by_wired"] == out["met_by_wired"]


@pytest.mark.parametrize("hours", [0, 5.5, -8, 14])
def test_offset_and_z_forms_agree(halted, hours):
    root, marker, text, epoch = halted
    same = _iso(epoch, hours)
    before = _iso(epoch - 1, hours)
    assert _call(root, keep_open=True, met_by={"R1": _entry(text, same)})["ok"]
    refused = _call(root, keep_open=True, met_by={"R1": _entry(text, before)})
    assert refused["met_by_unwired"]["R1"].startswith(op.EVIDENCE_BEFORE_COMMIT)
    assert _call(root, keep_open=True, met_by={"R1": _entry(text, _iso(epoch, z=True))})["ok"]


@pytest.mark.parametrize("bad", ["yesterday", "2026-12-01T00:00:00", "2026-12-01", "", 12345])
def test_an_unreadable_or_offsetless_value_refuses(halted, bad):
    root, marker, text, _ = halted
    out = _call(root, sha=text, met_by={"R1": _entry(text, bad)})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": op.EVIDENCE_TIME_UNREADABLE}


def test_an_unreadable_commit_refuses(halted, monkeypatch):
    root, marker, text, epoch = halted
    from coordinator_core.git import commit_walk

    real = commit_walk.commit_meta
    monkeypatch.setattr(commit_walk, "commit_meta", lambda common, sha: None if sha == text else real(common, sha))
    out = op._prove_met_by(root, {"R1": text}, {"R1": _entry(text, _iso(epoch + 1, z=True))})
    assert out[2] == {"R1": op.COMMIT_TIME_UNREADABLE} and not out[0]


def test_an_omitted_recorded_at_stamps_the_ops_own_start_time(halted):
    root, marker, text, epoch = halted
    out = _call(root, sha=text, met_by={"R1": {"sha": text, **PASS}})
    assert out["ok"], out
    stamp = out["met_by_wired"]["R1"]["recorded_at"]
    assert stamp.endswith("Z") and op._evidence_epoch(stamp) >= epoch
    assert _record(marker)["met_by_wired"]["R1"]["recorded_at"] == stamp


def test_a_supplied_recorded_at_never_replaces_the_rerun(halted, monkeypatch):
    root, marker, text, epoch = halted
    calls: list = []
    real = requirements_ledger._rerun_wired_commands
    monkeypatch.setattr(requirements_ledger, "_rerun_wired_commands", lambda r, items: calls.append(1) or real(r, items))
    assert _call(root, sha=text, met_by={"R1": _entry(text, _iso(epoch + 1, z=True))})["ok"]
    assert calls == [1]


def test_a_removed_target_refuses_and_names_the_repair(halted):
    root, marker, text, epoch = halted
    (root / "probe_ok.py").unlink()
    out = _call(root, sha=text, met_by={"R1": _entry(text, _iso(epoch + 1, z=True))})
    assert not out["ok"]
    reason = out["met_by_unwired"]["R1"]
    assert "restore the installed copy" in reason and "pending_oracle" in reason
    assert _record(marker)["status"] == "halted"


def test_a_plain_failure_keeps_its_reason_without_the_repair_text(halted):
    root, marker, text, epoch = halted
    _commit(root, "probe_fail.py", "raise SystemExit(1)\n")
    out = _call(root, sha=text, met_by={"R1": {"sha": text, "command": "python probe_fail.py", "observed": "x"}})
    assert out["met_by_unwired"] == {"R1": "exit 1"}


def _stamp_marker(marker: Path, sha: str, wired: dict) -> None:
    marker.write_text(
        json.dumps({**_record(marker), "met_by": {"R1": sha}, "met_by_wired": {"R1": wired}}), encoding="utf-8",
    )


def test_an_earlier_credit_without_recorded_at_does_not_count(halted):
    root, marker, text, epoch = halted
    _stamp_marker(marker, text, {"command": PASS["command"], "output": "ok"})
    out = _call(root, sha=text)
    assert not out["ok"] and "carry no met_by credit" in out["error"] and op.MISSING_RECORDED_AT in out["error"]


def test_an_earlier_credit_dated_before_its_commit_does_not_count(halted):
    root, marker, text, epoch = halted
    _stamp_marker(marker, text, {"command": PASS["command"], "output": "ok", "recorded_at": op._iso_utc(epoch - 1)})
    out = _call(root, sha=text)
    assert not out["ok"] and op.EVIDENCE_BEFORE_COMMIT in out["error"]


def test_an_earlier_credit_dated_at_its_commit_counts(halted):
    root, marker, text, epoch = halted
    _stamp_marker(marker, text, {"command": PASS["command"], "output": "ok", "recorded_at": op._iso_utc(epoch)})
    assert _call(root, sha=text)["ok"]
