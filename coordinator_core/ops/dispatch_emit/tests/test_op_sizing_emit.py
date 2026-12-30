"""--sizing emit: gate and footprint refused before any write; M+ receipt carries batons/uncommitted and planBlitz args."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path, PurePath

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, cli
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.session.record_homes import home_dir, record_path
from coordinator_core.win_portability import no_console_creationflags

REL = PurePath(record_path("", "sizings", "2026-10-02-emit.yaml")).as_posix()
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_ROUTE = {"XS": "dispatch", "S": "spec-dispatch", "M": "plan", "XL": "plan"}
_ACCEPTED = {"pm_quote": "yes", "on": "2026-10-02", "mode": "pm"}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    Path(home_dir(str(tmp_path), "sizings")).mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    return tmp_path


def _put(repo, tshirt: str = "M", **over) -> None:
    doc = {
        "schema": "sizing-object",
        "name": "emit fixture",
        "intent": "exercise the emit",
        "estimate": {"tshirt": tshirt, "provisional": True},
        "route": _ROUTE[tshirt],
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-emit-abc123",
        "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": _ACCEPTED},
    }
    doc.update(over)
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _emit(repo, *argv) -> int:
    return cli.main(["--ask", "--sizing", REL, "--repo-root", str(repo), *argv])


def _mjs(repo):
    return list(repo.rglob("*.workflow.mjs")) + list(repo.rglob("*.emitted.json"))


def test_scaffold_residue_in_a_settled_sizing_refused_naming_every_field_and_writes_nothing(repo, capsys: pytest.CaptureFixture[str]) -> None:
    _put(
        repo,
        "XS",
        intent="PLACEHOLDER intent",
        premise={"provenance": "unrecorded", "evidence": "PLACEHOLDER"},
    )
    rc = _emit(repo, "--writes", "a.py")
    err = capsys.readouterr().err
    assert rc != 0
    for field in ("intent", "premise.evidence", "premise.provenance"):
        assert field in err
    assert _mjs(repo) == []


def test_draft_sizing_is_sized_in_run_not_refused(repo) -> None:
    _put(
        repo,
        "XS",
        status="draft",
        intent="PLACEHOLDER intent",
        premise={"provenance": "unrecorded", "evidence": "PLACEHOLDER"},
    )
    assert _emit(repo, "--writes", "a.py") == 0
    scripts = list(repo.rglob("*.workflow.mjs"))
    assert len(scripts) == 1 and "phase('size')" in scripts[0].read_text(encoding="utf-8")


def test_writes_outside_repo_root_refused_and_nothing_written(repo, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "XS")
    outside = (repo.parent / "other-repo" / "a.py").as_posix()
    rc = _emit(repo, "--writes", outside)
    assert rc != 0 and "outside every git checkout" in capsys.readouterr().err
    assert _mjs(repo) == []


def test_xs_without_writes_still_emits(repo) -> None:
    _put(repo, "XS")
    assert _emit(repo) == 0


def test_writes_without_ask_is_a_usage_error(repo, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--plan", "x.md", "--writes", "a.py", "--repo-root", str(repo)]) != 0
    assert "--writes" in capsys.readouterr().err


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_accepted_m_receipt_carries_batons_and_uncommitted_and_planblitz_args(repo, capsys: pytest.CaptureFixture[str]) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, "M")
    assert _emit(repo) == 0
    out = capsys.readouterr().out
    reply = json.loads(out[out.index("{") : out.rindex("}") + 1])
    receipt = json.loads(open(reply["receipt"], encoding="utf-8").read())
    baton = receipt["batons"][0]
    assert baton.startswith(PurePath(home_dir("", "handoffs")).as_posix() + "/")
    assert receipt["uncommitted"] == [baton, REL]
    assert reply["batons"] == [baton] and reply["uncommitted"] == [baton, REL]
    text = open(reply["path"], encoding="utf-8").read()
    for key in ("provisionSidecarCli", "gateReportPath", "pluginAgentsAvailable"):
        assert key in text

    assert _emit(repo, "--force") == 0
    out = capsys.readouterr().out
    again = json.loads(out[out.index("{") : out.rindex("}") + 1])
    assert again["batons"] == [baton] and again["uncommitted"] == []


def test_gate_halt_raises_refusal_naming_kind(repo) -> None:
    from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit

    _put(repo, "M", route="pm-decision", xl_exit="accept_multi_session", interaction_mode="hands-on", exit_criterion={"statement": "done", "accepted": None})
    with pytest.raises(SizingFireRefused) as exc:
        _gate_sizing_at_emit(repo, REL, [])
    assert "touchpoint" in str(exc.value) and "sizing-accept-exit-criterion" in str(exc.value)


def test_gate_refusal_names_the_refusing_field(repo) -> None:
    from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit

    _put(repo, "M", status="shipped")
    with pytest.raises(SizingFireRefused) as exc:
        _gate_sizing_at_emit(repo, REL, [])
    assert "refusal" in str(exc.value) and "`status`" in str(exc.value)


def test_engine_xl_hands_on_unaccepted_is_not_a_touchpoint_halt(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import plan_blitz_args
    from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit

    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: "/x/provision-sidecar")
    _put(repo, "XL", route="plan", interaction_mode="hands-on", exit_criterion={"statement": "done", "accepted": None})
    assert "accept_pending" not in _gate_sizing_at_emit(repo, REL, [])


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_blitz_call_carries_a_nonempty_provision_sidecar_cli(repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import plan_blitz_args

    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: "/x/provision-sidecar")
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, "M")
    assert _emit(repo) == 0
    out = capsys.readouterr().out
    reply = json.loads(out[out.index("{") : out.rindex("}") + 1])
    text = open(reply["path"], encoding="utf-8").read()
    assert 'provisionSidecarCli:"/x/provision-sidecar"' in text


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_unresolvable_sidecar_cli_refuses_at_emit_and_writes_nothing(repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import plan_blitz_args

    monkeypatch.setattr(plan_blitz_args, "_default_sidecar_cli", lambda *a, **k: None)
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, "M")
    assert _emit(repo) != 0
    assert "provisionSidecarCli" in capsys.readouterr().err
    assert _mjs(repo) == []
