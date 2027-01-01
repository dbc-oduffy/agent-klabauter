"""A refire of a minted run whose sizing's register changed since the mint never starts the old rows."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _hso, _payload, _repo
from coordinator_core.ops.dispatch_emit import ask_compose, halted_run, op, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-11/2026-11-30-refire-changed.yaml"
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
STRAY = "please do, yes STRAY-TURN-MARK"
KEPT = "the real ask KEPT-ASK-MARK"


def _row(rid: str, text: str, anchor: str) -> dict:
    return {"id": rid, "source_text": text, "anchor": anchor, "status": "open", "surface": "internal"}


def _put(root: Path, rows: list) -> None:
    doc = {
        "schema": "sizing-object", "name": "refire fixture", "intent": "exercise the refire",
        "estimate": {"tshirt": "XS", "provisional": True}, "route": "dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-refire-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-11-30", "mode": "pm"}},
        "requirement_register": {"rows": rows},
    }
    path = root / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="\n")


def _with_stray() -> list:
    return [_row("R1", KEPT, "relayed"), _row("T22.1", STRAY, "pm_verbatims")]


def _without_stray() -> list:
    return [_row("R1", KEPT, "relayed")]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = _repo(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-1")
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    _put(root, _with_stray())
    return root


def _mint(root: Path) -> str:
    return op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=root)["run_id"]


_HANDED_SCRIPTS: list = []


@pytest.fixture(autouse=True)
def _emit_at_the_hand_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sizing's emit leaves the hook; run it in place and keep the script it wrote."""
    _HANDED_SCRIPTS.clear()

    def emit(root, params, run_id):
        _HANDED_SCRIPTS.append(mod._default_emit({**params, "preminted_run_id": run_id}, root)["path"])
        return True

    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", emit)


def _started(out: dict) -> Path:
    """The script the run starts from: the handed-off emit's, else the one the allow envelope names."""
    named = Path(_hso(out)["updatedInput"]["scriptPath"])
    assert _HANDED_SCRIPTS or not named.name.startswith("minted-notice-"), _hso(out)
    return Path(_HANDED_SCRIPTS[-1]) if named.name.startswith("minted-notice-") else named


def _run_of(script: Path) -> str:
    return script.name.removesuffix(".workflow.mjs")


def _requirements(root: Path, run_id: str) -> str:
    return (root / RECORD_DIR_ROOT / run_id / "requirements.md").read_text(encoding="utf-8")


def _live_ids(root: Path) -> set:
    return {r["run_id"] for r in run_token.live_records(root)}


def test_a_minted_unfired_run_whose_register_lost_rows_is_not_started(repo: Path) -> None:
    old = _mint(repo)
    assert STRAY in _requirements(repo, old)
    _put(repo, _without_stray())

    out = mod.evaluate(_payload(repo, {"sizing": REL}))

    script = _started(out)
    new = _run_of(script)
    assert _hso(out)["permissionDecision"] == "allow"
    assert new != old and old not in _live_ids(repo) and new in _live_ids(repo)
    assert STRAY not in script.read_text(encoding="utf-8")
    assert STRAY not in _requirements(repo, new)
    assert KEPT in _requirements(repo, new)


def test_a_runner_less_run_past_the_grace_is_named_in_the_reply_when_retired(repo: Path) -> None:
    old = _mint(repo)
    path = run_token._record_path(repo, old)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - 3600
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    _put(repo, _without_stray())

    out = mod.evaluate(_payload(repo, {"sizing": REL}))

    new = _run_of(_started(out))
    assert new != old and old not in _live_ids(repo)
    assert old in _hso(out)["additionalContext"] and "T22.1" in _hso(out)["additionalContext"]
    assert STRAY not in _requirements(repo, new)


def test_a_stopped_run_still_at_stage_minted_is_rebuilt_from_the_current_register(repo: Path) -> None:
    old = _mint(repo)
    rd = repo / RECORD_DIR_ROOT / old
    halted_run.mark_halted(rd, REL, {"halted": halted_run.MINTED_NOT_STARTED_HALT, "sizing_rel": REL})
    _put(repo, _without_stray())

    out = mod.evaluate(_payload(repo, {"sizing": REL}))

    assert _hso(out)["permissionDecision"] == "allow", _hso(out)["permissionDecisionReason"]
    script = _started(out)
    new = _run_of(script)
    assert new != old
    assert STRAY not in script.read_text(encoding="utf-8")
    assert STRAY not in _requirements(repo, new)


def test_an_unchanged_sizing_refires_the_same_run(repo: Path) -> None:
    old = _mint(repo)

    out = mod.evaluate(_payload(repo, {"sizing": REL}))

    assert _run_of(_started(out)) == old
    assert old in _live_ids(repo)
    assert STRAY in _requirements(repo, old)


def test_the_runs_own_register_writes_are_not_a_change(repo: Path) -> None:
    old = _mint(repo)
    rl.revise(repo, old, verbatim="a later EM revision")
    assert "a later EM revision" in (repo / REL).read_text(encoding="utf-8")

    assert rl.register_drift(repo, old, REL) == []
    out = mod.evaluate(_payload(repo, {"sizing": REL}))

    assert _run_of(_started(out)) == old


def test_a_reworded_or_superseded_row_is_a_change(repo: Path) -> None:
    old = _mint(repo)

    _put(repo, [_row("R1", KEPT + " reworded", "relayed"), _row("T22.1", STRAY, "pm_verbatims")])
    assert rl.register_drift(repo, old, REL) == ["R1"]

    _put(repo, [_row("R1", KEPT, "relayed"), {**_row("T22.1", STRAY, "pm_verbatims"), "status": "superseded"}])
    assert rl.register_drift(repo, old, REL) == ["T22.1"]


def test_a_run_past_stage_minted_is_never_retired_by_a_changed_register(repo: Path) -> None:
    old = _mint(repo)
    stage = repo / RECORD_DIR_ROOT / old / "run-stage.json"
    stage.write_text(json.dumps({"stage": "staged", "staged_at": "2026-11-30T18:00:00Z"}), encoding="utf-8")
    _put(repo, _without_stray())

    assert mod._retire_changed_sizing_run(repo, REL, old) == ""
    assert old in _live_ids(repo)


def test_a_lost_reply_resend_of_an_unchanged_sizing_returns_the_one_run(repo: Path) -> None:
    first = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)

    resent = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)

    assert resent["run_id"] == first["run_id"] and resent["deduped"] is True


def test_a_resend_after_the_register_changed_mints_from_the_current_register(repo: Path) -> None:
    first = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)
    _put(repo, _without_stray())

    resent = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)

    assert resent["run_id"] != first["run_id"] and "deduped" not in resent
    assert STRAY not in _requirements(repo, resent["run_id"])
    assert first["run_id"] not in _live_ids(repo)
