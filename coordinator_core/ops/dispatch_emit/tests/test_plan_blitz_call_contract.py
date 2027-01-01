"""Every ask route that embeds a planBlitz branch emits a call carrying plan-blitz's required keys.

plan-blitz refuses every baton without provisionSidecarCli, so a call missing a key halts every
M+ run at "no ready plan" rather than at emit.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import PurePath

import pytest

from coordinator_core.ops.dispatch_emit import cli, plan_blitz_args
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_op_sizing_emit import REL, _mjs, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.conftest import unshare_consts
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

# Real git repo built in _arrange; needs a real process.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REQUIRED = (
    "provisionSidecarCli",
    "spineCheckCli",
    "armingCheckCli",
    "pluginAgentsAvailable",
    "gateReportPath",
)

_ROUTES = {
    "ask": lambda repo: ["--ask", "add a thing", "--repo-root", str(repo)],
    "sizing": lambda repo: ["--sizing", REL, "--repo-root", str(repo)],
    "ask-sizing": lambda repo: ["--ask", "--sizing", REL, "--repo-root", str(repo)],
}


# The sizing routes mint a baton at emit, which reads the git common dir; the raw ask mints in-run.
_SPAWNS = (pytest.mark.cadence, pytest.mark.spawns_process)
_ROUTE_PARAMS = [
    pytest.param("ask", id="ask"),
    pytest.param("sizing", id="sizing", marks=_SPAWNS),
    pytest.param("ask-sizing", id="ask-sizing", marks=_SPAWNS),
]


def _arrange(repo, route) -> None:
    if route == "ask":
        return
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, "M")


@pytest.fixture
def resolvable(monkeypatch: pytest.MonkeyPatch, readable_bodies) -> None:
    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: "/x/provision-sidecar")
    monkeypatch.setattr(plan_blitz_args, "_default_spine_check_cli", lambda *a: "/x/plan-spine-check")
    monkeypatch.setattr(plan_blitz_args, "_default_arming_check_cli", lambda *a: "/x/can-report-red")


def _blitz_call(capsys) -> str:
    out = capsys.readouterr().out
    reply = json.loads(out[out.index("{") : out.rindex("}") + 1])
    text = open(reply["path"], encoding="utf-8").read()
    return unshare_consts(text, text.split("await planBlitz(", 1)[1].split("\n", 1)[0])


@pytest.mark.parametrize("route", _ROUTE_PARAMS)
def test_planblitz_call_carries_every_required_key(repo, capsys: pytest.CaptureFixture[str], resolvable, route) -> None:  # noqa: F811
    _arrange(repo, route)
    assert cli.main(_ROUTES[route](repo)) == 0
    if route == "ask":
        # A raw ask is sized in-run and embeds no plan-blitz stage, so it carries no call to check.
        out = capsys.readouterr().out
        reply = json.loads(out[out.index("{") : out.rindex("}") + 1])
        assert "await planBlitz(" not in open(reply["path"], encoding="utf-8").read()
        return
    call = _blitz_call(capsys)
    for key in _REQUIRED:
        assert key in call, f"{route}: planBlitz call lacks {key}"
    # Bound after the spread from the runtime sizing, which a raw ask mints in-run.
    assert call.rindex("gateReportPath: REPO_ROOT + '/' + _sizingRel") > call.index("...{")


@pytest.mark.parametrize("route", ["sizing", "ask-sizing"])
def test_planblitz_baton_carries_title_and_sizing_exit_criterion(repo, capsys: pytest.CaptureFixture[str], resolvable, route) -> None:  # noqa: F811
    _arrange(repo, route)
    assert cli.main(_ROUTES[route](repo)) == 0
    call = _blitz_call(capsys)
    assert 'title: _gate.baton?.title ?? "exercise the emit"' in call
    assert '_gate.exit_criterion ?? "done"' in call
    assert "undefined" not in call


@pytest.mark.parametrize("route", ["sizing", "ask-sizing"])
def test_planblitz_baton_falls_back_to_sizing_tshirt_and_route(repo, capsys: pytest.CaptureFixture[str], resolvable, route) -> None:  # noqa: F811
    """A chained or staged-resume gate seeds route null; the baton still carries the sizing's tshirt and route."""
    _arrange(repo, route)
    assert cli.main(_ROUTES[route](repo)) == 0
    call = _blitz_call(capsys)
    assert "sized: true, sizingObject: _sizingRel" in call
    assert 'tshirt: _gate.tshirt ?? "M"' in call
    assert 'route: _gate.baton?.route ?? _gate.route ?? "plan"' in call.replace("'", '"')


def test_default_resolve_carries_parallel_review_chatty_does_not(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    roster = {"plan_review": {
        "tiers": {"XXL": {"reviewers": [{"agentType": "a:x", "model": "m"}]}},
        "revise": {"step": "merged"},
    }}
    contract = tmp_path / "contract"
    contract.mkdir()
    (contract / "review-roster-fragment.json").write_text(json.dumps(roster), encoding="utf-8")
    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: None)
    default = plan_blitz_args.resolve(plugin_root=tmp_path, engine_root=None, sizing_abs="s")
    chatty = plan_blitz_args.resolve(plugin_root=tmp_path, engine_root=None, sizing_abs="s", chatty_run_id="r")
    assert default["parallelReview"]["tiers"] == {"a:x": ["XXL"]}
    assert "parallelReview" not in chatty and "chattyReview" in chatty


@pytest.mark.parametrize("route", _ROUTE_PARAMS)
def test_unresolvable_sidecar_refuses_at_emit_on_every_route(repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, route) -> None:  # noqa: F811
    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: None)
    _arrange(repo, route)
    assert cli.main(_ROUTES[route](repo)) != 0
    assert "provisionSidecarCli" in capsys.readouterr().err
    assert [p for p in _mjs(repo) if PurePath(p).suffix == ".mjs"] == []
