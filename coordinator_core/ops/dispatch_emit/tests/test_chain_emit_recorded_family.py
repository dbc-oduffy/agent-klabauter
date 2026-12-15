"""A chained emit resolves its family from the recorded `em_family`, never from host env; halt_refire carries it.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_recorded_family.py -q
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.em_family import CLAUDE_EMITTABLE

_SIZING = "state/sizings/2026-11-14-slice.yaml"
_PARENT = "ask-20261114T211100-aaaaaa"
_MODEL_OPT = re.compile(r"\bmodel:\s*'([^']*)'")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with an M sizing and a parent ask run; no EM session and no host marker resolves."""
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    monkeypatch.setattr(emit._em_family, "em_family", lambda _root: None)
    monkeypatch.setattr(emit._em_family, "host_family", lambda: None)
    monkeypatch.setattr(emit, "_UNCHECKED_FAMILY_REPORTED", [])
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-11-14")
    (tmp_path / _SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return tmp_path


def _parent(repo: Path, **fields) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    d = record_dir(repo, _PARENT)
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": _SIZING, **fields}) + "\n", encoding="utf-8")


def _emit(repo: Path) -> dict:
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    return _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(repo), "chain_parent": _PARENT})


def _run_json(repo: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return json.loads((record_dir(repo, run_id) / "run.json").read_text(encoding="utf-8"))


def test_a_codex_em_submit_chains_to_an_emit_that_resolves_family_codex(repo, capsys) -> None:
    _parent(repo, em_family="codex")
    reply = _emit(repo)
    assert "error" not in reply
    assert _run_json(repo, reply["run_id"])["em_family"] == "codex"
    assert "pins stand unchecked" not in capsys.readouterr().err
    pins = _MODEL_OPT.findall(Path(reply["path"]).read_text(encoding="utf-8"))
    assert any(pin not in CLAUDE_EMITTABLE for pin in pins)


def test_a_chain_with_no_recorded_family_records_none(repo) -> None:
    _parent(repo)
    reply = _emit(repo)
    assert "error" not in reply
    assert "em_family" not in _run_json(repo, reply["run_id"])


def test_the_recorded_family_is_write_once_and_a_chain_inherits_it(repo) -> None:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    _parent(repo)
    assert ledger.record_em_family(repo, _PARENT, "codex") is True
    assert ledger.record_em_family(repo, _PARENT, "claude") is False
    assert ledger.record_em_family(repo, _PARENT, "nope") is False
    assert ledger.recorded_em_family(repo, _PARENT) == "codex"
    reply = _emit(repo)
    assert _run_json(repo, reply["run_id"])["em_family"] == "codex"


def test_a_dispatch_emit_param_cannot_set_the_family(repo) -> None:
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    _parent(repo)
    reply = _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(repo), "chain_parent": _PARENT, "em_family": "codex"})
    assert "error" in reply


def test_halt_refire_carries_em_family_to_the_successor(repo) -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    succ = "ask-20261114T211200-bbbbbb"
    _parent(repo, em_family="codex")
    record_dir(repo, succ).mkdir(parents=True)
    (record_dir(repo, succ) / "run.json").write_text(json.dumps({"sizing_rel": _SIZING}) + "\n", encoding="utf-8")
    assert halt_refire.inherit_predecessor_state(repo, succ, _PARENT)["ok"] is True
    assert _run_json(repo, succ)["em_family"] == "codex"


def test_a_recorded_family_with_no_liveness_stack_is_returned_but_not_bound(repo) -> None:
    from coordinator_core.ops.dispatch_emit import em_family as _em_family
    from coordinator_core.ops.dispatch_emit import op

    _parent(repo, em_family="codex")
    assert op._EMIT_LIVENESS.get() is None
    assert op._recorded_em_family(repo, _PARENT, "ask-20261114T211300-cccccc") == "codex"
    assert _em_family.recorded_family() is None
