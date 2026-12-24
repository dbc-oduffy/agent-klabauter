"""A refire through dispatch.ask_stage carries a plan row that returned DONE with its delta still uncommitted; a row without both facts still refuses."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.reply_sidecar import read_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_resumes_incident import _git

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

HALTED_RUN = "warp-2026-12-09-halted-20261209T114400-186c8c"
REFIRE_RUN = "warp-2026-12-09-halted-20261209T130000-aaaaaa"
DELIVERABLE = "dlv-t-111111"
ROWS = [("C1", ["some/c1.py"]), ("C2", ["some/c2.py"])]


def _write(root, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def _spine() -> str:
    body = ""
    for rid, writes in ROWS:
        body += f"- id: {rid}\n  title: T{rid}\n  disposition: open\n  writes:\n"
        body += "".join(f"    - {w}\n" for w in writes)
    return f"---\nrun_id: fixture\ndeliverable_id: {DELIVERABLE}\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n"


def _world(repo, *, returns: dict, c1_dirty: bool) -> None:
    """A committed plan; a halted run recording `returns` and no kept.json; a refire run resumed from it."""
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, PLAN_REL, _spine())
    _put(repo, tshirt="S", route="spec-dispatch")
    for rel in ("some/c1.py", "some/c2.py"):
        _write(repo, rel, "v = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plan")
    if c1_dirty:
        _write(repo, "some/c1.py", "v = 1\n")
    halted = repo / RECORD_DIR_ROOT / HALTED_RUN
    _write(repo, f"{RECORD_DIR_ROOT}/{HALTED_RUN}/run.json", json.dumps({"sizing_rel": REL}) + "\n")
    if returns:
        row_returns.write(halted, returns)
    _write(repo, f"{RECORD_DIR_ROOT}/{REFIRE_RUN}/run.json", json.dumps({"sizing_rel": REL, "resumed_from": HALTED_RUN}) + "\n")
    assert not (halted / "kept.json").exists()


def _refire(repo, monkeypatch) -> dict:
    """The gate's verdict leaves C1 out of its resume rows (the b083d7/ca6a0b shape); the stage runs through the op seam."""
    from dataclasses import replace

    real = ask_gate.gate

    def gate_without_c1(*args, **kwargs):
        verdict = real(*args, **kwargs)
        return replace(verdict, resume_rows=[r for r in (verdict.resume_rows or ()) if r != "C1"])

    monkeypatch.setattr(ask_gate, "gate", gate_without_c1)
    reply = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)
    manifest = reply.get("manifest")
    if isinstance(manifest, dict) and manifest.get("error"):
        return manifest
    assert "C2" in reply["resume_rows"] and "C1" not in reply["resume_rows"], reply
    return ask_stage._handler({"run_id": REFIRE_RUN, "plan_path": PLAN_REL, "only_rows": list(reply["resume_rows"])}, repo)


def test_a_done_row_with_uncommitted_writes_is_carried_with_a_reason_naming_the_return(repo, monkeypatch):  # noqa: F811
    _world(repo, returns={"C1": "DONE: C1 wrote its file"}, c1_dirty=True)
    out = _refire(repo, monkeypatch)
    assert "error" not in out, out
    manifest = read_reply(repo, out["manifest_handle"])
    assert "C2" in {r["id"] for r in manifest["rows"]}
    dropped = {d["id"]: d["reason"] for d in manifest["dropped_rows"]}
    assert set(dropped) == {"C1"}
    assert HALTED_RUN in dropped["C1"] and "DONE" in dropped["C1"] and "some/c1.py" in dropped["C1"]


def test_a_row_with_no_done_return_still_refuses(repo, monkeypatch):  # noqa: F811
    _world(repo, returns={}, c1_dirty=True)
    out = _refire(repo, monkeypatch)
    assert out["error"].startswith("ROWS-DROPPED-WITHOUT-REASON") and "C1" in out["error"], out


def test_a_partial_return_with_uncommitted_writes_still_refuses(repo, monkeypatch):  # noqa: F811
    _world(repo, returns={"C1": "PARTIAL: C1 half done"}, c1_dirty=True)
    out = _refire(repo, monkeypatch)
    assert out["error"].startswith("ROWS-DROPPED-WITHOUT-REASON") and "C1" in out["error"], out


def test_a_done_row_whose_writes_are_clean_is_not_credited_as_kept_unlanded(repo, monkeypatch):  # noqa: F811
    _world(repo, returns={"C1": "DONE: C1 wrote its file"}, c1_dirty=False)
    out = _refire(repo, monkeypatch)
    assert "error" not in out, out
    dropped = {d["id"]: d["reason"] for d in read_reply(repo, out["manifest_handle"])["dropped_rows"]}
    assert "not re-run" in dropped["C1"] and "delta still uncommitted" not in dropped["C1"]
