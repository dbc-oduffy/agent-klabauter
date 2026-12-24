"""The mint-only call names a run without composing its script; a later emit writes the script onto that record."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, detached_emit, minted_run, op, run_token
from coordinator_core.ops.dispatch_emit import pipeline_compose
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import run_base_rel
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import REL, _put, _rows
from coordinator_core.ops.dispatch_emit.tests.test_op_research_per_group import _Admitted, _FIXTURE, _sizing
from coordinator_core.ops.dispatch_emit.tests.test_run_base_recorded_at_submission import (
    _commit, _git, _script_base,
)
from coordinator_core.warm import breadcrumb

_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    import coordinator_core.ops.dispatch_emit as pkg

    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    (root / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(pkg, "admission", _Admitted, raising=False)
    _commit(root, "a.txt")
    return root


def _plain(repo):
    _put(repo)
    return {"ask": True, "sizing_path": REL, "target_root": str(repo)}


def _research(repo, monkeypatch):
    monkeypatch.setattr(op, "_pipeline_content_root", lambda: _FIXTURE)
    return {"from_sizing": _sizing(repo, "A")}


def _no_compose(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a mint-only call composed a script")

    monkeypatch.setattr(ask_compose, "compose_ask_script", boom)
    monkeypatch.setattr(pipeline_compose, "compose_chain_parts", boom)


def _mint(repo, monkeypatch, params):
    with monkeypatch.context() as patched:
        _no_compose(patched)
        return op._dispatch_emit(params, repo, _mint_only=True)


def _script(repo, run_id):
    return repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"


def _assert_minted(repo, run_id):
    run_dir = repo / RECORD_DIR_ROOT / run_id
    assert minted_run.is_minted_only(run_dir)
    assert json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "minted"
    assert run_token.minted_at(repo, run_id) is not None
    assert not _script(repo, run_id).exists()


def _wipe_run(repo, run_id):
    run_token.discard(repo, run_id)
    for path in (repo / RECORD_DIR_ROOT / run_id, repo / "scratch" / "warp" / run_id):
        shutil.rmtree(path, ignore_errors=True)
    for path in (repo / RUN_DIR_ROOT).glob(f"{run_id}.*"):
        path.unlink()


@pytest.mark.parametrize("shape", ["plain", "research"])
def test_mint_only_names_the_run_and_the_later_emit_writes_the_inline_script(repo, monkeypatch, shape):
    params = _plain(repo) if shape == "plain" else _research(repo, monkeypatch)
    reply = _mint(repo, monkeypatch, params)
    run_id = reply["run_id"]
    assert reply["ok"] and "path" not in reply
    _assert_minted(repo, run_id)

    later = op._dispatch_emit({**params, "preminted_run_id": run_id}, repo)
    assert later["run_id"] == run_id and not later.get("error") and not later.get("deduped"), later
    deferred = _script(repo, run_id).read_text(encoding="utf-8")

    _wipe_run(repo, run_id)
    inline = op._dispatch_emit({**params, "preminted_run_id": run_id}, repo)
    assert inline["run_id"] == run_id, inline
    assert _script(repo, run_id).read_text(encoding="utf-8") == deferred


def test_the_later_emit_keeps_the_base_of_the_mint_and_adds_no_second_row(repo, monkeypatch):
    params = _plain(repo)
    run_id = _mint(repo, monkeypatch, params)["run_id"]
    head = (repo / run_base_rel(run_id)).read_text(encoding="utf-8").strip()
    rows = _rows(repo)
    assert rows
    assert _commit(repo, "b.txt") != head
    op._dispatch_emit({**params, "preminted_run_id": run_id}, repo)
    assert _script_base(repo, run_id) == head
    assert _rows(repo) == rows
    assert rl.read_run(repo / RECORD_DIR_ROOT / run_id)["sizing_rel"] == REL


def test_a_refused_later_emit_is_recorded_and_keeps_the_minted_run(repo, monkeypatch):
    params = _plain(repo)
    run_id = _mint(repo, monkeypatch, params)["run_id"]

    def refuse(*args, **kwargs):
        raise ask_compose.AskComposeRefused("no compose today")

    monkeypatch.setattr(ask_compose, "compose_ask_script", refuse)
    with pytest.raises(ask_compose.AskComposeRefused):
        op._dispatch_emit({**params, "preminted_run_id": run_id}, repo)
    assert "no compose today" in op._emit_failure.read(repo, run_id)
    assert (repo / RECORD_DIR_ROOT / run_id / "run-stage.json").is_file()
    assert run_token.minted_at(repo, run_id) is not None


def test_a_pending_handover_refuses_the_mint_and_leaves_nothing(repo, monkeypatch):
    params = _plain(repo)
    with breadcrumb.hold_handover_pending():
        reply = _mint(repo, monkeypatch, params)
    assert reply["status"] == "handover_pending" and "run_id" not in reply
    base = repo / RECORD_DIR_ROOT
    assert not base.exists() or not any(p.is_dir() for p in base.iterdir())
    assert not run_token.held_records_for(repo, sizing_rel=REL)


def test_a_pending_handover_refuses_a_research_mint(repo, monkeypatch):
    params = _research(repo, monkeypatch)
    with breadcrumb.hold_handover_pending():
        reply = _mint(repo, monkeypatch, params)
    assert reply["status"] == "handover_pending" and "run_id" not in reply
    assert not run_token.held_records_for(repo, sizing_rel=params["from_sizing"])


@pytest.mark.parametrize("shape", ["plain", "research"])
def test_the_detached_child_starts_a_mint_only_run(repo, monkeypatch, shape):
    params = _plain(repo) if shape == "plain" else _research(repo, monkeypatch)
    run_id = _mint(repo, monkeypatch, params)["run_id"]
    spill = repo / f"spill{detached_emit.HAND_OFF_SUFFIX}"
    spill.write_text(json.dumps(params), encoding="utf-8")
    fired = []
    code = detached_emit.run(
        repo, run_id, 0, spill,
        emit=lambda p, root: op._dispatch_emit(p, root),
        fire=lambda *args, **kwargs: fired.append(args[1]),
    )
    assert code == 0 and fired == [run_id]


def test_mint_only_is_refused_on_a_route_with_no_run_to_name(repo):
    with pytest.raises(ValueError, match="mint-only"):
        op._dispatch_emit({"plan_path": "p.md", "output_path": "o.mjs"}, repo, _mint_only=True)


def test_mint_only_is_no_request_param(repo):
    reply = op._dispatch_emit({**_plain(repo), "_mint_only": True}, repo)
    assert reply.get("error")
