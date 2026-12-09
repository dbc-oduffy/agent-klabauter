"""The headless broker pins a RAG op's headless_fire_id to its own fire, and the handlers honour it over a same-run legacy dir."""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest

from coordinator_core.ops.dispatch_emit import headless_transcript, rag_use, run_rag_use_op, stage_rag_gate_op
from coordinator_core.ops.workflow_fire import headless

FIRE = "6" * 32
RUN = "ask-20261208T000000-abc123"
OPS = ("dispatch.run_rag_use", "dispatch.stage_rag_gate", "dispatch.docs_check_rag_gate")


def _broker_params(tmp_path, monkeypatch, op, run_id):
    """Params the broker hands `_invoke_source` when a script calls `op` with a stale fire id for `run_id`."""
    if not shutil.which("node"):
        pytest.skip("node unavailable")
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    script = tmp_path / "wrapper.mjs"
    script.write_text(
        "export const meta = {};\n"
        f"return await engineOp({json.dumps(op)}, {{run_id: {json.dumps(run_id)}, headless_fire_id: 'stale'}});\n",
        encoding="utf-8")
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps({
        "run_id": RUN, "fire_id": FIRE, "repo_root": str(repo), "backend": "mistral", "executor": "headless",
        "script_path": str(script), "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "caller_session_id": "11111111-2222-3333-4444-555555555555", "artifact_dir": str(artifacts), "timeout_s": 20,
    }), encoding="utf-8")
    seen: list = []

    def invoke(called_op, params, *args):
        seen.append((called_op, params))
        return {"ok": True}

    monkeypatch.setattr(headless, "_invoke_source", invoke)
    headless.execute(record_path, terminal_runner=lambda *a, **k: None)
    return seen


@pytest.mark.parametrize("op", OPS)
def test_broker_pins_a_matching_run_id_and_leaves_another_run_unchanged(tmp_path, monkeypatch, op):
    matched = _broker_params(tmp_path / "match", monkeypatch, op, RUN)
    assert matched == [(op, {"run_id": RUN, "headless_fire_id": FIRE})]
    other = _broker_params(tmp_path / "other", monkeypatch, op, "another-run")
    assert other == [(op, {"run_id": "another-run", "headless_fire_id": "stale"})]


def test_the_pinned_id_reaches_the_exact_reader_in_both_handlers(tmp_path, monkeypatch):
    seen: list[dict] = []

    def read(root, run, **kw):
        seen.append(kw)
        return headless_transcript.HeadlessEvidence(None, None, (), "absent")

    monkeypatch.setattr(headless_transcript, "read_headless_evidence", read)
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: "rag")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    params = {"repo_root": str(tmp_path), "run_id": RUN, "headless_fire_id": FIRE, "session_id": "no-such-session"}

    for handler in (run_rag_use_op._handler, stage_rag_gate_op._handler):
        out = handler(dict(params))
        assert out["unavailable_reason"] == stage_rag_gate_op.FIRE_UNAVAILABLE

    assert seen == [{"expected_fire": FIRE}, {"expected_fire": FIRE}]
