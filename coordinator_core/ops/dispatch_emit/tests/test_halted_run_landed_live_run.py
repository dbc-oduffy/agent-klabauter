"""dispatch.record_halted_run_landed credits a ``met_by`` row only on the judge's live re-run of its command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import coordinator_core
from coordinator_core.testing import git_setup
from coordinator_core import git_ancestry
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SOLO = "warp-2026-11-30-live-20261130T000000-abcdef"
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


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)


@pytest.fixture
def halted(tmp_path):
    """A repo with tracked probes, the halt commit (blocking R1), then a text commit and a ``.py`` commit."""
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "before")
    _commit(tmp_path, "probe_ok.py", "print('ok')\n")
    _commit(tmp_path, "probe_fail.py", "raise SystemExit(1)\n")
    marker = tmp_path / "state" / "warp" / SOLO / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({"status": "halted", "halted": "ledger-check", "sizing_rel": None, "blocking": ["R1"]}), encoding="utf-8",
    )
    _git(tmp_path, "add", "--", "state")
    _git(tmp_path, "commit", "-q", "-m", "halt")
    text = _commit(tmp_path, "after.txt")
    code = _commit(tmp_path, "mod.py", "x = 1\n")
    return tmp_path, marker, text, code


def _call(root, **params):
    return op._handler({"run_id": SOLO, **params}, root)


def _record(marker: Path) -> dict:
    return json.loads(marker.read_text(encoding="utf-8"))


def test_a_bare_sha_credits_nothing_and_prints_the_repair_call(halted):
    root, marker, text, code = halted
    out = _call(root, sha=code, met_by={"R1": text})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": "bare-sha: no command and observed"}
    assert "carry no met_by credit" in out["error"] and f'"sha": "{text}"' in out["error"]
    assert '"command": "<read-only command that exercises the row>"' in out["error"]
    assert f"resume_run_id: {SOLO}" in out["error"] and "pending_oracle" in out["error"]
    assert "python -m coordinator_core.invoke <read op>" in out["error"]
    assert _record(marker)["status"] == "halted" and "met_by" not in _record(marker)


def test_a_passing_command_credits_the_row_and_stores_the_proof(halted):
    root, marker, text, code = halted
    out = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS}})
    assert out["ok"], out
    wired = out["met_by_wired"]["R1"]
    assert out["met_by"] == {"R1": text} and (wired["command"], wired["output"]) == (PASS["command"], "ok")
    assert op._evidence_epoch(wired["recorded_at"]) >= int(_git(root, "show", "-s", "--format=%ct", text))
    assert "met_by_unwired" not in out
    record = _record(marker)
    assert record["status"] == "landed" and record["met_by"] == {"R1": text}
    assert record["met_by_wired"] == out["met_by_wired"]


def _commit_epoch(root: Path, sha: str) -> int:
    return int(_git(root, "show", "-s", "--format=%ct", sha))


def test_evidence_recorded_before_its_commit_credits_nothing_and_the_same_second_credits(halted):
    root, marker, text, code = halted
    at = _commit_epoch(root, text)
    early = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS, "recorded_at": op._iso_utc(at - 1)}})
    assert not early["ok"] and early["met_by_unwired"]["R1"].startswith(op.EVIDENCE_BEFORE_COMMIT)
    assert "met_by" not in _record(marker)
    same = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS, "recorded_at": op._iso_utc(at) }})
    assert same["ok"], same
    assert same["met_by_wired"]["R1"]["recorded_at"] == op._iso_utc(at)


def test_a_subsecond_recorded_at_floors_to_its_second(halted):
    root, _, text, code = halted
    at = _commit_epoch(root, text)
    same = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS, "recorded_at": op._iso_utc(at)[:-1] + ".900Z"}})
    assert same["ok"], same


@pytest.mark.parametrize("stamp", ["yesterday", "2026-12-01T01:49:05", 5])
def test_unreadable_evidence_time_credits_nothing(halted, stamp):
    root, _, text, code = halted
    out = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS, "recorded_at": stamp}})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": op.EVIDENCE_TIME_UNREADABLE}


def test_a_check_whose_target_is_gone_credits_nothing_and_names_the_repair(halted):
    root, marker, text, code = halted
    (root / "probe_ok.py").unlink()
    out = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS}})
    assert not out["ok"] and "target is missing" in out["met_by_unwired"]["R1"]
    assert "restore the installed copy" in out["met_by_unwired"]["R1"]
    assert _record(marker)["status"] == "halted"


def test_a_failing_command_credits_nothing(halted):
    root, marker, text, code = halted
    out = _call(root, sha=code, met_by={"R1": {"sha": text, "command": "python probe_fail.py", "observed": "x"}})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": "exit 1"}
    assert _record(marker)["status"] == "halted"


@pytest.mark.parametrize("missing", ["command", "observed"])
def test_a_missing_field_credits_nothing(halted, missing):
    root, marker, text, code = halted
    entry = {"sha": text, **{k: v for k, v in PASS.items() if k != missing}}
    out = _call(root, sha=code, met_by={"R1": entry})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": f"missing-{missing}"}


@pytest.mark.parametrize("inert", ["git rev-parse HEAD", "echo ok", "true", "date", "env", "printenv HOME"])
def test_an_inert_command_is_not_a_live_path(halted, inert):
    root, marker, text, code = halted
    out = _call(root, sha=code, met_by={"R1": {"sha": text, "command": inert, "observed": "x"}})
    assert not out["ok"] and out["met_by_unwired"] == {"R1": op.NOT_A_LIVE_PATH}
    assert _record(marker)["status"] == "halted"


def test_grep_proves_a_commit_with_no_py_change_but_not_one_that_changes_py(halted):
    root, marker, text, code = halted
    grep = {"command": "grep -c . after.txt", "observed": "1"}
    refused = _call(root, sha=code, met_by={"R1": {"sha": code, **grep}})
    assert not refused["ok"] and refused["met_by_unwired"] == {"R1": op.NOT_A_LIVE_PATH}
    out = _call(root, sha=code, met_by={"R1": {"sha": text, **grep}})
    assert out["ok"], out


def test_the_judges_rerun_function_runs_once_for_the_call(halted, monkeypatch):
    root, _, text, code = halted
    seen: list = []
    real = requirements_ledger._rerun_wired_commands

    def spy(repo_root, items):
        items = list(items)
        seen.append((Path(repo_root), items))
        return real(repo_root, items)

    monkeypatch.setattr(requirements_ledger, "_rerun_wired_commands", spy)
    out = _call(root, sha=code, met_by={"R1": {"sha": text, **PASS}})
    assert out["ok"], out
    assert len(seen) == 1 and seen[0][0] == root
    assert seen[0][1] == [{"wired": True, "command": PASS["command"], "observed": "ok"}]


def test_a_bare_sha_never_reaches_the_rerun(halted, monkeypatch):
    root, _, text, code = halted
    monkeypatch.setattr(requirements_ledger, "_rerun_wired_commands", lambda *a, **k: pytest.fail("re-ran a bare sha"))
    assert not _call(root, sha=code, met_by={"R1": text})["ok"]


def test_abbreviated_shas_resolve_once_and_land_full(halted, monkeypatch):
    root, marker, text, code = halted
    calls: list = []
    real = git_ancestry.resolve_commit_prefixes
    monkeypatch.setattr(git_ancestry, "resolve_commit_prefixes", lambda p, cwd=None: calls.append(list(p)) or real(p, cwd=cwd))
    out = _call(root, sha=code[:10], met_by={"R1": {"sha": text[:9], **PASS}})
    assert out["ok"], out
    assert out["sha"] == code and out["met_by"] == {"R1": text}
    assert [c for c in calls if c] == [[code[:10], text[:9]]]
    assert _record(marker)["met_by"] == {"R1": text}


def test_keep_open_credits_a_proved_row_and_refuses_when_none_is_proved(halted):
    root, marker, text, _ = halted
    refused = _call(root, keep_open=True, met_by={"R1": text})
    assert not refused["ok"] and refused["met_by_unwired"] == {"R1": "bare-sha: no command and observed"}
    assert "pass met_by=" in refused["error"] and "requires met_by" not in refused["error"]
    assert "met_by" not in _record(marker)
    out = _call(root, keep_open=True, met_by={"R1": {"sha": text, **PASS}})
    assert out["ok"] and out["kept_open"] is True and out["met_by_wired"]["R1"]["output"] == "ok"
    record = _record(marker)
    assert record["status"] == "halted" and record["met_by"] == {"R1": text} and "R1" in record["met_by_wired"]


def test_an_earlier_bare_credit_does_not_bypass_the_rule(halted):
    root, marker, text, code = halted
    marker.write_text(json.dumps({**_record(marker), "met_by": {"R1": text}}), encoding="utf-8")
    out = _call(root, sha=code)
    assert not out["ok"] and "carry no met_by credit" in out["error"] and f'"sha": "{text}"' in out["error"]


def test_a_proved_credit_survives_a_later_call_that_adds_another_row(halted):
    root, marker, text, code = halted
    marker.write_text(json.dumps({**_record(marker), "blocking": ["R1", "R2"]}), encoding="utf-8")
    assert _call(root, keep_open=True, met_by={"R1": {"sha": text, **PASS}})["ok"]
    assert _call(root, keep_open=True, met_by={"R2": {"sha": code, **PASS}})["ok"]
    record = _record(marker)
    assert record["met_by"] == {"R1": text, "R2": code} and set(record["met_by_wired"]) == {"R1", "R2"}
    assert _call(root, sha=code)["ok"]


def test_a_route_with_no_standing_halt_lands_without_the_credit(tmp_path):
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "before")
    marker = tmp_path / "state" / "warp" / SOLO / "halted.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"status": "halted", "halted": "ledger-check", "sizing_rel": None}), encoding="utf-8")
    _git(tmp_path, "add", "--", "state")
    _git(tmp_path, "commit", "-q", "-m", "halt")
    after = _commit(tmp_path, "after")
    out = _call(tmp_path, sha=after, met_by={"R1": after})
    assert out["ok"], out
    assert "met_by" not in out and out["met_by_unwired"] == {"R1": "bare-sha: no command and observed"}


def test_the_entry_point_refuses_a_bare_sha_then_credits_a_rerun_command(halted):
    root, marker, text, code = halted
    engine = Path(coordinator_core.__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(engine), *filter(None, [os.environ.get("PYTHONPATH")])])}

    def invoke(params: dict) -> dict:
        done = subprocess.run(
            [
                sys.executable, "-m", "coordinator_core.invoke", op.OP_NAME, json.dumps(params), "--repo", str(root),
                "--allow-unstamped-dispatch",
            ],
            cwd=str(engine), env=env, capture_output=True, text=True, timeout=120, **no_console_creationflags(),
        )
        return json.loads(done.stdout)

    refused = invoke({"run_id": SOLO, "sha": code, "met_by": {"R1": text}})
    reply = refused.get("result", refused)
    assert reply.get("ok") is False and "met_by_unwired" in reply and "pass met_by=" in reply["error"], refused
    assert _record(marker)["status"] == "halted"

    landed = invoke({"run_id": SOLO, "sha": code, "met_by": {"R1": {"sha": text, "command": "grep -c . after.txt", "observed": "1"}}})
    reply = landed.get("result", landed)
    assert reply["ok"] is True and reply["met_by_wired"]["R1"]["output"] == "1", landed
    assert _record(marker)["status"] == "landed"
