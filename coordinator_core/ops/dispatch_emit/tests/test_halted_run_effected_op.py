"""dispatch.record_halted_run_effected: a no-write halted run closes with an effect receipt and a land-ref convergence."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, upstream_behind
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_effected as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "warp-2026-12-11-sync-20261211T000000-abcdef"
LANDED_OP = "dispatch.record_halted_run_landed"


def _git(repo: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _commit(root, "seed")
    return root


def _record(root: Path) -> Path:
    return root / "state" / "warp" / RUN


def _halt(root: Path, status: str = "halted", **extra) -> Path:
    record = _record(root)
    record.mkdir(parents=True, exist_ok=True)
    (record / "halted.json").write_text(
        json.dumps({"status": status, "halted": "x", "sizing_rel": None, **extra}), encoding="utf-8",
    )
    return record


def _marker(root: Path) -> dict:
    return json.loads((_record(root) / "halted.json").read_text(encoding="utf-8"))


def _call(root: Path, **params):
    return op._handler(params, root)


@pytest.fixture
def checks(monkeypatch):
    """Stub `upstream_behind.check` with a current verdict; the list records each call."""
    calls: list = []

    def fake(root, run_id=None, **kw):
        calls.append(run_id)
        return upstream_behind.Verdict(upstream_behind.MERGED, 0, 0, "origin/main")

    monkeypatch.setattr(upstream_behind, "check", fake)
    return calls


def test_halted_no_write_run_closes_with_receipt(repo, checks):
    _halt(repo)
    out = _call(repo, run_id=RUN, effect="synced the land ref")
    assert out["ok"] is True and out["run_id"] == RUN
    assert out["receipt"]["effect"] == "synced the land ref"
    assert out["receipt"]["land_ref_state"] == upstream_behind.MERGED
    assert out["receipt"]["at"].endswith("Z")
    assert out["recorded"] == f"state/warp/{RUN}/halted.json"
    marker = _marker(repo)
    assert marker["status"] == "effected" and marker["receipt"] == out["receipt"]
    assert checks == [RUN]


def test_resumed_run_with_no_live_successor_closes(repo, checks):
    _halt(repo, status="resumed")
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is True and _marker(repo)["status"] == "effected"


def test_close_lands_a_scoped_records_commit(repo, checks):
    _halt(repo)
    out = _call(repo, run_id=RUN, effect="x")
    assert "records_commit_error" not in out
    if "records_commit" in out:
        assert _git(repo, "log", "-1", "--format=%s").startswith(f"{op.OP_NAME}: {RUN}")
        assert "halted.json" in _git(repo, "show", "--name-only", "--format=", "HEAD")


@pytest.mark.parametrize("status", ["landed", "superseded", "closed", "effected"])
def test_non_halted_marker_refuses_and_writes_nothing(repo, checks, status):
    _halt(repo, status=status)
    before = (_record(repo) / "halted.json").read_bytes()
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is False and f"is {status}" in out["error"]
    assert (_record(repo) / "halted.json").read_bytes() == before
    assert checks == []


def test_absent_marker_refuses(repo, checks):
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is False and "no halt record" in out["error"]
    assert checks == []


def test_withheld_path_refuses_naming_landed_op(repo, checks):
    _halt(repo, run_artifacts={"withheld": {"src/a.py": "reason"}})
    before = (_record(repo) / "halted.json").read_bytes()
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is False and LANDED_OP in out["error"] and "src/a.py" in out["error"]
    assert (_record(repo) / "halted.json").read_bytes() == before
    assert checks == []


def test_declared_writes_refuses_naming_landed_op(repo, checks):
    record = _halt(repo)
    (record / "declared_writes.json").write_text(json.dumps(["src/a.py"]), encoding="utf-8")
    before = (record / "halted.json").read_bytes()
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is False and LANDED_OP in out["error"] and "src/a.py" in out["error"]
    assert (record / "halted.json").read_bytes() == before
    assert checks == []


@pytest.mark.parametrize("body", ["[]", '["", "  "]'])
def test_empty_declared_writes_still_closes(repo, checks, body):
    record = _halt(repo)
    (record / "declared_writes.json").write_text(body, encoding="utf-8")
    assert _call(repo, run_id=RUN, effect="x")["ok"] is True


def test_unparseable_declared_writes_refuses(repo, checks):
    record = _halt(repo)
    (record / "declared_writes.json").write_text("{not json", encoding="utf-8")
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is False and LANDED_OP in out["error"]
    assert _marker(repo)["status"] == "halted"


@pytest.mark.parametrize("params", [{"effect": "x"}, {"run_id": "", "effect": "x"}, {"run_id": "../x", "effect": "x"}])
def test_bad_run_id_refuses(repo, checks, params):
    assert _call(repo, **params)["ok"] is False


@pytest.mark.parametrize("effect", [None, "", "   ", 3])
def test_bad_effect_refuses_and_writes_nothing(repo, checks, effect):
    _halt(repo)
    out = _call(repo, run_id=RUN, effect=effect)
    assert out["ok"] is False and "effect" in out["error"]
    assert _marker(repo)["status"] == "halted" and checks == []


def test_unmerged_land_ref_is_recorded_not_refused(repo, monkeypatch):
    _halt(repo)
    refusal = upstream_behind.Verdict(
        upstream_behind.DIVERGED, 1, 1, "origin/main", "land ref main is 1 ahead of and 1 behind origin/main", {"next_action": "rebase"},
    )
    monkeypatch.setattr(upstream_behind, "check", lambda root, run_id=None, **kw: refusal)
    out = _call(repo, run_id=RUN, effect="x")
    assert out["ok"] is True
    assert out["receipt"]["land_ref_state"] == upstream_behind.DIVERGED
    assert out["receipt"]["land_ref_remedy"] == {"next_action": "rebase"}
    assert _marker(repo)["status"] == "effected"


def test_diverged_branch_converges_through_the_real_check(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _commit(root, "seed")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "-q", "-u", "origin", "HEAD")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _commit(other, "theirs")
    _git(other, "push", "-q", "origin", "HEAD")
    _git(root, "fetch", "-q", "origin")
    _commit(root, "ours")
    _halt(root)
    _git(root, "add", "--", "state")
    _git(root, "commit", "-q", "-m", "halt record")
    out = _call(root, run_id=RUN, effect="synced")
    assert out["ok"] is True
    assert out["receipt"]["land_ref_state"] == upstream_behind.MERGED
    assert upstream_behind.check(root, RUN, mutate=False).state in (upstream_behind.AHEAD, upstream_behind.CURRENT)
