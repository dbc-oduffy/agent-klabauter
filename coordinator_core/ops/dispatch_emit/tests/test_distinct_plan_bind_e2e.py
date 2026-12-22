"""The three distinct-plan ops, reached through the op registry, on a halted run and an off-tree draft."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.ops.dispatch_emit import distinct_plan_bind_op as bind_op
from coordinator_core.ops.dispatch_emit import plan_bind_contract as pbc
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_resume_record import resolve_fingerprint_plan
from coordinator_core.ops.dispatch_emit.tests import distinct_plan_fixture as fx

OPS = (pbc.OP_PREFLIGHT_DISTINCT_PLAN, pbc.OP_BIND_DISTINCT_PLAN, pbc.OP_STAGE_BOUND_PLAN)


@pytest.fixture()
def built(tmp_path: Path) -> dict:
    return fx.build(tmp_path / "fixture")


def _call(op: str, built: dict, params: dict) -> dict:
    handler = ipc.get_op_handler(op)
    assert handler is not None, f"{op} is not registered"
    return handler(params, Path(built["repo"]) / ".git")


def _params(built: dict, sha: str | None = None, **extra: str) -> dict:
    return {
        "run_id": built["run_id"], "draft_path": built["draft_path"],
        "plan_sha256": sha or built["plan_sha256"], **extra,
    }


def _tree(root: Path) -> dict:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
        for p in root.rglob("*")
    }


def _originals(root: Path) -> dict:
    record = record_dir(root, fx.RUN)
    paths = [record / "halted.json", record / "resume.json", record / fx.EVIDENCE_FILE, root / fx.OLD_PLAN]
    return {p: p.read_bytes() for p in paths}


def test_preflight_bind_stage_on_the_fixture(built: dict) -> None:
    root = Path(built["repo"])
    originals = _originals(root)
    before = _tree(root)

    pre = _call(pbc.OP_PREFLIGHT_DISTINCT_PLAN, built, _params(built))
    assert pre["ok"] is True, pre
    assert _tree(root) == before
    assert pre["dispatchable_rows"] == ["C4"]
    assert pre["writes"]["union"] == list(fx.WRITES)
    assert [r["id"] for r in pre["retired_rows"]] == ["C1", "C2"]
    assert [(r["id"], r["waits_on"]) for r in pre["waiting_rows"]] == [("C3", ["C4"])]
    assert pre["owed_evidence"]["C3"]["ids"] == list(fx.EVIDENCE_IDS)
    assert set(pre["carried"]["chain"]) == set(fx.CHAIN)
    assert [r["row_id"] for r in pre["stage_view"]["rows"]] == ["C4"], pre["stage_view"]
    assert pre["stage_view"]["refusal"] is None
    assert pre["plan"]["would_bind_to"] != fx.OLD_PLAN

    bound = _call(pbc.OP_BIND_DISTINCT_PLAN, built, _params(built, scope_approval_id=fx.SCOPE_APPROVAL_ID))
    assert bound["ok"] is True and bound["applied"] is True, bound
    plan_rel = pre["plan"]["would_bind_to"]
    assert (root / plan_rel).read_bytes() == Path(built["draft_path"]).read_bytes()
    assert resolve_fingerprint_plan(root, fx.RUN, fx.SIZING) == plan_rel
    notes = {e["note"] for e in rl.carried_notes(root, fx.RUN)}
    assert {f"Hold {r} as written." for r in fx.REGISTER} <= notes and fx.STOP_SENTENCE in notes

    staged = _call(pbc.OP_STAGE_BOUND_PLAN, built, {"run_id": fx.RUN, "plan_sha256": built["plan_sha256"]})
    assert staged["ok"] is True, staged
    assert staged["rows"] == ["C4"] and staged["fired"] is False and staged["plan_path"] == plan_rel
    record = record_dir(root, fx.RUN)
    receipt = json.loads((record / pbc.BOUND_RECEIPT_FILE).read_text(encoding="ascii"))
    assert receipt["retired_resume_rows"] == ["C1", "C2"]
    assert receipt["scope_approval"] == {
        "id": fx.SCOPE_APPROVAL_ID, "plan_sha256": built["plan_sha256"], "rows": ["C4"]}
    assert receipt["plan_stop_replaced"] == [fx.STOP_SENTENCE]
    assert json.loads((record / "manifest.json").read_text(encoding="utf-8"))["retired_resume_rows"] == ["C1", "C2"]
    assert not list(root.rglob("*.emitted.json"))
    assert run_token.minted_at(root, fx.RUN) is None
    assert _originals(root) == originals


def test_a_one_byte_draft_change_is_refused_by_all_three_ops(built: dict) -> None:
    root = Path(built["repo"])
    draft = Path(built["draft_path"])
    bytes_before = draft.read_bytes()
    draft.write_bytes(bytes_before + b" ")
    before = _tree(root)
    for op in OPS[:2]:
        reply = _call(op, built, _params(built, scope_approval_id=fx.SCOPE_APPROVAL_ID))
        assert reply["ok"] is False, reply
    assert _tree(root) == before
    assert _call(OPS[2], built, {"run_id": fx.RUN, "plan_sha256": built["plan_sha256"]})["ok"] is False
    assert _tree(root) == before

    draft.write_bytes(bytes_before)
    assert _call(OPS[1], built, _params(built, scope_approval_id=fx.SCOPE_APPROVAL_ID))["ok"] is True
    changed = hashlib.sha256(bytes_before + b" ").hexdigest()
    before = _tree(root)
    assert _call(OPS[2], built, {"run_id": fx.RUN, "plan_sha256": changed})["ok"] is False
    assert _tree(root) == before


def test_a_reader_sees_the_bound_plan_only_after_the_last_write(
    built: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(built["repo"])
    seen: list = []
    write = bind_op._write

    def spy(path: Path, data: bytes) -> None:
        seen.append(pbc.bound_plan(root, fx.RUN))
        write(path, data)
        seen.append(pbc.bound_plan(root, fx.RUN))

    monkeypatch.setattr(bind_op, "_write", spy)
    reply = _call(OPS[1], built, _params(built, scope_approval_id=fx.SCOPE_APPROVAL_ID))
    assert reply["ok"] is True, reply
    assert len(seen) >= 6 and all(s is None for s in seen[:-1]) and seen[-1] is not None
