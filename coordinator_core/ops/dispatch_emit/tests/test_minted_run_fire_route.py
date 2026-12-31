"""minted_run.fire_route and the ``fire_params`` a start reply carries for the script it names."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.minted_run import RUN_SCRIPT_SUFFIX
from coordinator_core.session.caller_env import bind_caller_env

pytestmark = pytest.mark.complete

RUN = "warp-2026-12-16-fire-route-c1-20260101T000000-aaaaaa"
SCRIPT = f"{RUN_DIR_ROOT}/{RUN}{RUN_SCRIPT_SUFFIX}"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script\n", encoding="utf-8")
    return tmp_path


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_fire_route_hashes_the_bytes_and_copies_args(repo: Path) -> None:
    args = {"repoRoot": "x", "runToken": "t"}
    route = minted_run.fire_route(repo, RUN, str(repo / SCRIPT), args, backend="claude")
    assert route == {"script_path": str(repo / SCRIPT), "expected": _sha(str(repo / SCRIPT)), "executor": "headless",
                     "backend": "claude", "args": args, "run_id": RUN}
    assert route["args"] is not args


def test_direct_start_reply_routes_the_script_it_names(repo: Path) -> None:
    out = minted_run._start(repo, RUN, wait=False)
    assert out["ok"], out
    params = out["fire_params"]
    assert params["script_path"] == out["script_path"]
    assert params["expected"] == _sha(out["script_path"])
    assert params["args"] == {"repoRoot": repo.as_posix()}
    token = run_token.escrowed(repo, RUN)
    assert token in Path(out["script_path"]).read_text(encoding="utf-8")
    assert token not in json.dumps(out)


def test_reader_start_reply_routes_the_run_script(repo: Path) -> None:
    (repo / SCRIPT).write_text("await workflow({})\n", encoding="utf-8")
    out = minted_run._start(repo, RUN, wait=False)
    assert out["ok"], out
    params = out["fire_params"]
    assert Path(params["script_path"]) == (repo / SCRIPT).resolve()
    assert params["expected"] == _sha(params["script_path"])
    assert params["args"] == out["fire_args"] and params["args"]["runToken"]


def test_refused_start_carries_no_fire_params(repo: Path) -> None:
    (repo / SCRIPT).unlink()
    out = minted_run._start(repo, RUN, wait=False)
    assert not out["ok"]
    assert "fire_params" not in out


def test_backend_prefers_run_stage_then_caller_vendor_then_codex(repo: Path) -> None:
    with bind_caller_env({}):
        assert minted_run._run_backend(repo, RUN) == "codex"
    with bind_caller_env({"COORDINATOR_AGENT_VENDOR": "claude"}):
        assert minted_run._run_backend(repo, RUN) == "claude"
        stage = repo / RECORD_DIR_ROOT / RUN / "run-stage.json"
        stage.parent.mkdir(parents=True, exist_ok=True)
        stage.write_text(json.dumps({"backend": "grok"}), encoding="utf-8")
        assert minted_run._run_backend(repo, RUN) == "grok"
        stage.write_text(json.dumps({"backend": "bogus"}), encoding="utf-8")
        assert minted_run._run_backend(repo, RUN) == "claude"


@pytest.mark.parametrize("live", [False, True])
def test_start_handoff_offers_takeover_only_for_an_ended_owner(repo, monkeypatch, live):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.session import liveness

    route = {"version": 1, "session_id": "prior-em", "provider": "claude", "worker_provider": "codex"}
    ledger.start(repo, RUN, verified_em_route=route)
    monkeypatch.setattr(liveness, "session_live", lambda sid: live and sid == "prior-em")
    reply = minted_run._start(repo, RUN, wait=False)
    assert reply["ok"]
    params = reply["fire_params"]
    if live:
        assert "takeover" not in params and params["backend"] == "codex"
    else:
        assert params["takeover"] is True and "backend" not in params
    assert params["run_id"] == RUN and run_token.escrowed(repo, RUN) not in json.dumps(reply)
    assert ledger.route_from_lineage(repo, RUN) == route
