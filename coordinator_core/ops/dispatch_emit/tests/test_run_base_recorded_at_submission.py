"""Every ask run records its base at submission, equal to the base its composed script carries."""

from __future__ import annotations

import json
import re

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, cli, op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import parent_record_rel, run_base_rel
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import REL, _put
from coordinator_core.testing.tmp_git_repo import tmp_git

_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


def _inlined(script):
    """`script` with a hoisted sha put back: the shortener may write `const _k='<sha>'; let _runBase = _k;`."""
    for name, sha in re.findall(r"const ([\w$]+) ?= ?[\"']([0-9a-f]{40})[\"']", script):
        script = re.sub(rf"let _runBase ?= ?{re.escape(name)}(?![\w$])", f"let _runBase = '{sha}'", script)
    return script


def _git(root, *args):
    return tmp_git(root, *args).stdout.strip()


def _commit(root, name):
    (root / name).write_text(name, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", name)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(tmp_path, "config", key, value)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def _submit(repo, *args):
    assert cli.main(["--ask", *args, "--repo-root", str(repo)]) == 0


def _run_id(repo):
    (run_id,) = [p.name for p in (repo / RECORD_DIR_ROOT).iterdir() if p.is_dir()]
    return run_id


def _recorded(repo, run_id):
    return (repo / run_base_rel(run_id)).read_text(encoding="utf-8").strip()


def _script_base(repo, run_id):
    (script,) = repo.rglob(f"{run_id}.workflow.mjs")
    shas = set(re.findall(r"let _runBase ?= ?[\"']([0-9a-f]{40})[\"']", _inlined(script.read_text(encoding="utf-8"))))
    (sha,) = shas
    return sha


@pytest.mark.parametrize("args", [("add a thing",), ("--sizing", REL)], ids=["raw-ask", "sizing"])
def test_a_submission_records_the_base_its_script_carries(repo, capsys, args):
    head = _commit(repo, "a.txt")
    if args[0] == "--sizing":
        _put(repo)
    _submit(repo, *args)
    run_id = _run_id(repo)
    assert _recorded(repo, run_id) == _script_base(repo, run_id) == head


def _reserve(repo):
    """The sizing names the reserved run under a parent whose record exists."""
    run_id, parent = "ask-20261103T204519-b06bad", "ask-parent-20261103T204500-cccccc"
    _put(repo)
    doc = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    doc["em_analysis"] = {"ask_parent": f"{parent} {run_id}"}
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    record = repo / parent_record_rel(parent)
    record.parent.mkdir(parents=True)
    record.write_text("{}\n", encoding="utf-8")
    return run_id


def test_a_reserved_run_records_the_base_its_script_carries_though_head_moves(repo, capsys, monkeypatch):
    head = _commit(repo, "a.txt")
    run_id = _reserve(repo)
    real = ask_compose.compose_ask_script

    def compose_then_neighbour(**kw):
        script = real(**kw)
        _commit(repo, "neighbour.txt")
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose_then_neighbour)
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL, "reserved_run_id": run_id}, repo_root=repo)
    assert reply["run_id"] == run_id
    assert _recorded(repo, run_id) == _script_base(repo, run_id) == head


def test_a_commit_landing_during_the_emit_leaves_record_and_script_on_one_base(repo, capsys, monkeypatch):
    head = _commit(repo, "a.txt")
    real = ask_compose.compose_ask_script

    def compose_then_neighbour(**kw):
        script = real(**kw)
        _commit(repo, "neighbour.txt")
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose_then_neighbour)
    _submit(repo, "add a thing")
    run_id = _run_id(repo)
    assert _git(repo, "rev-parse", "HEAD") != head
    assert _recorded(repo, run_id) == _script_base(repo, run_id) == head


def test_a_re_emit_of_the_same_run_keeps_its_earlier_base(repo, capsys):
    head = _commit(repo, "a.txt")
    run_id = "ask-20261103T204518-b06bac"
    op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)
    _commit(repo, "neighbour.txt")
    op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)
    assert _recorded(repo, run_id) == head


def test_an_inherited_base_is_recorded_over_head(repo, capsys):
    halted = _commit(repo, "a.txt")
    _commit(repo, "landed.txt")
    op._start_requirements(
        {"root": repo, "run_id": "ask-20261103T204518-b06bac", "sizing_rel": None, "prompt": "x",
         "inherited_base": halted},
        all_of_pm_ask=False,
    )
    assert _recorded(repo, "ask-20261103T204518-b06bac") == halted


@pytest.mark.parametrize("failing", ["_pin_run_records", "_emit_script_file"])
def test_a_failed_emit_of_a_new_run_leaves_no_base(repo, monkeypatch, capsys, failing):
    _commit(repo, "a.txt")

    def boom(*a, **kw):
        raise RuntimeError("late failure")

    monkeypatch.setattr(op, failing, boom)
    with pytest.raises(RuntimeError):
        cli.main(["--ask", "add a thing", "--repo-root", str(repo)])
    assert not list(repo.glob("scratch/warp/*/run-base"))


def test_a_refused_duplicate_emit_keeps_the_base_the_live_run_recorded(repo, monkeypatch, capsys):
    head = _commit(repo, "a.txt")
    run_id = "ask-20261103T204518-b06bac"

    def live_twin_records_then_refused(**kw):
        op._seed_run_base(repo, run_id, head)
        raise RuntimeError("refused duplicate")

    monkeypatch.setattr(ask_compose, "compose_ask_script", live_twin_records_then_refused)
    with pytest.raises(RuntimeError, match="refused duplicate"):
        op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)
    assert _recorded(repo, run_id) == head


def test_a_re_emit_of_an_older_halted_run_takes_its_halted_base(repo, capsys):
    halted = _commit(repo, "a.txt")
    run_id = "ask-20261103T204518-b06bac"
    op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)
    (repo / run_base_rel(run_id)).unlink()
    marker = repo / RECORD_DIR_ROOT / run_id / "halted.json"
    marker.write_text(json.dumps({"status": "halted", "halted": "test_verdict_empty", "run_base_sha": halted}),
                      encoding="utf-8")
    _commit(repo, "neighbour.txt")
    op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)
    assert _recorded(repo, run_id) == _script_base(repo, run_id) == halted


def test_a_repo_with_no_commits_still_submits_and_records_nothing(repo, capsys):
    _submit(repo, "add a thing")
    assert not list(repo.glob("scratch/warp/*/run-base"))
