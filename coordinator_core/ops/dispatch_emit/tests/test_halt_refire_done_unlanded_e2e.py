"""A halted run records every row that returned DONE and did not land as kept, so the refire stages it and never refuses it."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage, kept_work, land_run_halt, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.reply_sidecar import read_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_resumes_incident import _git
from coordinator_core.ops.dispatch_emit.tests.conftest import records_commit_sha

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

HALTED_RUN = "warp-2026-12-08-halted-20261208T114400-186c8c"
REFIRE_RUN = "warp-2026-12-08-halted-20261208T130000-aaaaaa"
DELIVERABLE = "dlv-t-111111"
RETURN_TEXT = "DONE: X wrote its file; the dependent never started"
ROWS = [
    ("C0", "coded", ["some/c0.py"], None),
    ("X", "open", ["some/x.py"], None),
    ("D", "open", ["some/d.py"], "X"),
]


def _spine() -> str:
    body = ""
    for rid, disp, writes, dep in ROWS:
        body += f"- id: {rid}\n  title: T{rid}\n  disposition: {disp}\n  writes:\n"
        body += "".join(f"    - {w}\n" for w in writes)
        if dep:
            body += f"  depends_on:\n    - chunk: {dep}\n      gate_kind: output-consumption-runtime\n      note: n\n"
    return f"---\nrun_id: fixture\ndeliverable_id: {DELIVERABLE}\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n"


def _write(root, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def _seed(repo) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, PLAN_REL, _spine())
    _put(repo, tshirt="S", route="spec-dispatch")
    for rel in ("some/c0.py", "some/x.py", "some/d.py"):
        _write(repo, rel, "v = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plan")
    record = f"{RECORD_DIR_ROOT}/{HALTED_RUN}"
    _write(repo, f"{record}/ask.md", "ask\n")
    _write(repo, f"{record}/run.json", json.dumps({"sizing_rel": REL}) + "\n")


def _halt(repo, x_paths: list, others: dict | None = None) -> dict:
    """Halt the run through the halted-record landing with row X returned DONE and D never started."""
    chunks = {"X": x_paths, **(others or {})}
    built = []
    for cid, paths in chunks.items():
        _write(repo, f"reports/{cid}.md", f"DONE: {cid}\n")
        built.append(ChunkCommit(id=cid, title=cid, paths=tuple(paths), report=f"reports/{cid}.md"))
    marker = render_marker(CommitRequest(chunks=tuple(built), session_id=None, repo_root=None, plan_path=PLAN_REL))
    _write(repo, "run.mjs", f"{marker}\n")
    halted = {"halted": "dependents_unstarted", "reason": "D never started", "plan": PLAN_REL, "sizing": REL}
    params = {
        "script_path": "run.mjs", "run_id": HALTED_RUN, HALTED_RECORD_PARAM: halted,
        row_returns.CONSUMED_RETURNS_PARAM: {"X": RETURN_TEXT},
    }
    return land_run_halt.land(repo, repo, params)


def _refire(repo) -> dict:
    reply = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)
    assert reply.get("halt") is None, reply
    assert "X" in reply["resume_rows"], reply
    return ask_stage._handler(
        {"run_id": REFIRE_RUN, "plan_path": PLAN_REL, "only_rows": list(reply["resume_rows"])}, repo
    )


def _assert_kept_and_staged(repo) -> None:
    kept = kept_work.read(repo / RECORD_DIR_ROOT / HALTED_RUN)["chunks"]
    assert "X" in kept, f"kept.json carries no entry for the DONE-unlanded row X: {sorted(kept)}"
    staged = _refire(repo)
    assert "error" not in staged, staged
    rows = {r["id"]: r for r in read_reply(repo, staged["manifest_handle"])["rows"]}
    assert "X" in rows


def test_a_done_row_whose_withheld_writes_were_never_landed_is_kept_and_the_refire_stages_it(repo):  # noqa: F811
    _seed(repo)
    _write(repo, "some/x.py", "v = 1\n")
    out = _halt(repo, ["some/x.py"])
    records_commit_sha(out)
    kept = kept_work.read(repo / RECORD_DIR_ROOT / HALTED_RUN)["chunks"]
    assert set(kept["X"]["paths"]) == {"some/x.py"}
    _assert_kept_and_staged(repo)


def test_a_done_row_none_of_whose_declared_paths_is_withheld_is_kept_with_its_return(repo):  # noqa: F811
    _seed(repo)
    out = _halt(repo, ["some/x.py"])
    assert out["committed"] is True, out
    kept = kept_work.read(repo / RECORD_DIR_ROOT / HALTED_RUN)["chunks"]
    assert "X" in kept, f"kept.json carries no entry for the DONE-unlanded row X: {sorted(kept)}"
    assert kept["X"].get("return") == row_returns.digest(RETURN_TEXT)
    _assert_kept_and_staged(repo)


def test_a_done_row_whose_only_path_a_peer_chunk_declares_first_is_kept(repo):  # noqa: F811
    _seed(repo)
    _write(repo, "some/x.py", "v = 1\n")
    _write(repo, "peer/p.py", "v = 1\n")
    out = _halt(repo, ["some/x.py"], others={"P": ["some/x.py", "peer/p.py"]})
    records_commit_sha(out)
    _assert_kept_and_staged(repo)
