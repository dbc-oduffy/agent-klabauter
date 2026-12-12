"""verify_fire_receipt: MATCH, MISMATCH and MISSING verdicts, and the dispatch.emit reply key."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.op import _dispatch_emit, emission_receipt_path
from coordinator_core.ops.dispatch_emit.tests.test_op import _write_fixture_plan
from coordinator_core.ops.workflow_fire.receipt import verify_fire_receipt
from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

pytestmark = pytest.mark.complete


def _script(tmp_path, body=b"export const x = 1;\r\n", sha=None):
    script = tmp_path / "s.workflow.mjs"
    script.write_bytes(body)
    digest = sha if sha is not None else hashlib.sha256(body).hexdigest()
    (tmp_path / "s.workflow.mjs.emitted.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    return script


def test_match_on_raw_bytes_and_uppercase_receipt_digest(tmp_path):
    body = b"a\r\nb\r\n"
    script = _script(tmp_path, body, sha=hashlib.sha256(body).hexdigest().upper())
    verdict = verify_fire_receipt(script)
    assert verdict["verdict"] == "MATCH"
    assert verdict["sha256"] == hashlib.sha256(body).hexdigest()
    assert verdict["path"] == script.as_posix()
    assert "detail" not in verdict


def test_mismatch_when_bytes_edited_after_the_receipt(tmp_path):
    script = _script(tmp_path)
    script.write_bytes(script.read_bytes() + b"// edited\n")
    verdict = verify_fire_receipt(script)
    assert verdict["verdict"] == "MISMATCH"
    assert verdict["detail"]


def test_missing_when_no_receipt(tmp_path):
    script = _script(tmp_path)
    (tmp_path / "s.workflow.mjs.emitted.json").unlink()
    verdict = verify_fire_receipt(script)
    assert verdict["verdict"] == "MISSING"
    assert "no emit receipt" in verdict["detail"]


def test_missing_when_receipt_unparseable_or_shaless_or_script_absent(tmp_path):
    script = _script(tmp_path)
    receipt = tmp_path / "s.workflow.mjs.emitted.json"
    receipt.write_text("{not json", encoding="utf-8")
    assert verify_fire_receipt(script)["verdict"] == "MISSING"
    receipt.write_text(json.dumps({"plan": "p"}), encoding="utf-8")
    assert verify_fire_receipt(script)["verdict"] == "MISSING"
    receipt.write_text(json.dumps([1]), encoding="utf-8")
    assert verify_fire_receipt(script)["verdict"] == "MISSING"
    script.unlink()
    assert verify_fire_receipt(script)["verdict"] == "MISSING"


def test_dispatch_emit_reply_carries_the_verdict_beside_the_receipt_path(tmp_path, monkeypatch):
    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    plan_path = _write_fixture_plan(tmp_path)
    output_path = tmp_path / "emitted.mjs"
    reply = _dispatch_emit({"plan_path": str(plan_path), "output_path": str(output_path)})
    assert reply["receipt"] == str(emission_receipt_path(output_path.resolve()))
    assert reply["receipt_verdict"]["verdict"] == "MATCH"
    assert reply["receipt_verdict"]["sha256"] == reply["sha256"]
    assert reply["receipt_verdict"]["path"].endswith("emitted.mjs")
    assert reply["receipt_verdict"]["path"] == Path(reply["path"]).as_posix()


def test_every_verdict_names_an_absolute_script_path_even_for_a_relative_or_missing_script(tmp_path, monkeypatch):
    script = _script(tmp_path)
    monkeypatch.chdir(tmp_path)
    for target, expected in ((Path(script.name), "MATCH"), (Path("gone.workflow.mjs"), "MISSING")):
        verdict = verify_fire_receipt(target)
        assert verdict["verdict"] == expected
        assert verdict["path"] == (tmp_path / target.name).as_posix()
        assert Path(verdict["path"]).is_absolute()


def test_a_reemit_with_a_repo_relative_output_path_still_carries_an_absolute_matching_verdict_path(tmp_path, monkeypatch):
    for var in SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    plan_path = _write_fixture_plan(tmp_path)
    monkeypatch.chdir(tmp_path)
    reply = _dispatch_emit({"plan_path": str(plan_path), "output_path": "rel/again.mjs"}, tmp_path)
    verdict = reply["receipt_verdict"]
    assert verdict["verdict"] == "MATCH"
    assert verdict["path"] and Path(verdict["path"]).is_absolute()
    assert Path(verdict["path"]).name == "again.mjs"
    assert Path(verdict["path"]).read_bytes() and Path(verdict["path"]).exists()
