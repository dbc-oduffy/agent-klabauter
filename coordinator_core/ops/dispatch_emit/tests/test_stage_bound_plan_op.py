"""`dispatch.stage_bound_plan` stages the bound plan's rows with its own receipt and rolls back on refusal."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import stage_bound_plan_op as op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SIZING = "state/sizings/2026-12-14-bound.yaml"
PLAN = "docs/plans/2026-12/bound-abc.md"
FILES = ("manifest.json", "run-stage.json", "stage-receipt.json", "bound-stage-receipt.json")


def _plan(status: str = "draft", extra_rows: str = "", body: str = "build it") -> str:
    return (
        f"---\ntitle: fixture\ncreated: 2026-12-14\nstatus: {status}\nsizing_object: {SIZING}\n"
        f"register_claims:\n  sizing: {SIZING}\n  rows: [R1]\n---\n# F\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: gone\n  change_kind: code-edit\n  surface: pkg/c1.py\n  writes: [pkg/c1.py]\n"
        "  disposition: voided\n"
        "- id: C4\n  title: build\n  change_kind: code-edit\n  surface: pkg/c4.py\n  writes: [pkg/c4.py]\n"
        f"  register_rows: [R1]\n  body: {body}\n{extra_rows}"
        "- id: C3\n  title: prove\n  change_kind: code-edit\n  surface: pkg/c3.py\n  writes: [pkg/c3.py]\n"
        "  register_rows: [R1]\n  depends_on:\n    - chunk: C4\n      gate_kind: output-consumption-runtime\n"
        "      note: x\n```\n"
    )


def _repo(
    root: Path, status: str = "draft", approval: str | None = "ap-1", bind: bool = True, **plan_kwargs: str
) -> str:
    (root / ".git").mkdir()
    for rel, text in (
        (PLAN, _plan(status, **plan_kwargs)),
        (SIZING, "schema: sizing-object\nname: bound\nestimate:\n  tshirt: M\nroute: plan\nrequirement_register:\n"
                 "  rows:\n  - id: R1\n    source_text: first\n    anchor: relayed\n    surface: internal\n"
                 "    status: open\n    claimed_by: []\n"),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    sha = hashlib.sha256((root / PLAN).read_bytes()).hexdigest()
    record = record_dir(root, "r1")
    record.mkdir(parents=True)
    if bind:
        (record / "plan-bind.json").write_text(json.dumps({
            "state": "bound", "bind_id": "b1", "plan_path": PLAN, "plan_sha256": sha, "source_path": "/x/p.md",
            "scope_approval_id": approval, "previous_plan_edge": None, "chain": ["r1"], "carried": [],
        }), encoding="utf-8")
    return sha


def _bytes(root: Path) -> dict:
    record = record_dir(root, "r1")
    return {n: (record / n).read_bytes() if (record / n).is_file() else None for n in FILES}


def test_stages_only_the_dispatchable_rows_with_its_own_receipt(tmp_path: Path) -> None:
    sha = _repo(tmp_path)
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply
    assert reply["rows"] == ["C4"] and reply["plan_path"] == PLAN and reply["fired"] is False
    record = record_dir(tmp_path, "r1")
    receipt = json.loads((record / "bound-stage-receipt.json").read_text(encoding="ascii"))
    assert receipt["rows"] == ["C4"] and receipt["plan_path"] == PLAN and receipt["plan_sha256"] == sha
    assert receipt["bind_id"] == "b1" and receipt["scope_approval_id"] == "ap-1" and receipt["fired"] is False
    assert receipt["fence"] == ["pkg/c4.py"] and receipt["previous_manifest_sha256"] is None
    assert receipt["manifest_sha256"] == hashlib.sha256((record / "manifest.json").read_bytes()).hexdigest()
    assert not list(tmp_path.rglob("*.emitted.json"))
    assert run_token.minted_at(tmp_path, "r1") is None


def test_the_earlier_manifest_is_recoverable_by_sha(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import stage_ancestry

    sha = _repo(tmp_path)
    record = record_dir(tmp_path, "r1")
    (record / "manifest.json").write_bytes(b'{"rows": []}\n')
    old = hashlib.sha256(b'{"rows": []}\n').hexdigest()
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply
    assert stage_ancestry.find(record, old).manifest == b'{"rows": []}\n'
    receipt = json.loads((record / "bound-stage-receipt.json").read_text(encoding="ascii"))
    assert receipt["previous_manifest_sha256"] == old


@pytest.mark.parametrize("case", ["no_bind", "other_sha", "changed_bytes", "no_approval", "bad_row"])
def test_a_refused_stage_leaves_the_record_byte_identical(tmp_path: Path, case: str) -> None:
    sha = _repo(tmp_path, approval=None if case == "no_approval" else "ap-1", bind=case != "no_bind")
    record = record_dir(tmp_path, "r1")
    for name in FILES:
        (record / name).write_bytes(b'{"earlier": true}\n')
    params: dict = {"run_id": "r1", "plan_sha256": sha}
    if case == "other_sha":
        params["plan_sha256"] = "0" * 64
    if case == "changed_bytes":
        (tmp_path / PLAN).write_bytes((tmp_path / PLAN).read_bytes() + b" ")
    if case == "bad_row":
        params["rows"] = ["C3"]
    before = _bytes(tmp_path)
    reply = op.stage_bound(tmp_path, params)
    assert reply["ok"] is False, reply
    assert _bytes(tmp_path) == before


def test_a_failed_receipt_write_restores_the_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = _repo(tmp_path)
    (record_dir(tmp_path, "r1") / "bound-stage-receipt.json").write_bytes(b"earlier\n")
    before = _bytes(tmp_path)

    def fail(*args, **kwargs):
        monkeypatch.undo()
        raise OSError("disk full")

    monkeypatch.setattr(op, "atomic_write_bytes", fail)
    with pytest.raises(OSError):
        op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert _bytes(tmp_path) == before


def test_an_approved_plan_needs_no_scope_approval(tmp_path: Path) -> None:
    sha = _repo(tmp_path, status="approved", approval=None)
    reply = op._handler({"run_id": "r1", "plan_sha256": sha}, tmp_path / ".git")
    assert reply.get("ok") is True, reply


def test_a_scope_approval_admits_any_plan_status(tmp_path: Path) -> None:
    sha = _repo(tmp_path, status="proposed")
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply


def _receipt(root: Path) -> dict:
    return json.loads((record_dir(root, "r1") / "bound-stage-receipt.json").read_text(encoding="ascii"))


def test_the_manifest_and_receipt_list_the_retired_rows(tmp_path: Path) -> None:
    voided = "- id: C2\n  title: gone too\n  change_kind: code-edit\n  surface: pkg/c2.py\n  writes: [pkg/c2.py]\n"
    sha = _repo(tmp_path, extra_rows=voided + "  disposition: voided\n")
    record = record_dir(tmp_path, "r1")
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1"}, {"id": "C2"}, {"id": "OLD"}]}), encoding="utf-8"
    )
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply
    raw = (record / "manifest.json").read_bytes()
    assert json.loads(raw)["retired_resume_rows"] == ["C1", "C2", "OLD"]
    receipt = _receipt(tmp_path)
    assert receipt["retired_resume_rows"] == ["C1", "C2", "OLD"]
    assert receipt["manifest_sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt["scope_approval"] == {"id": "ap-1", "plan_sha256": sha, "rows": ["C4"]}
    assert receipt["plan_stop_replaced"] == [] and receipt["plan_stop_kept"] == []
    assert not any("Plan stop lifted" in t for t in _briefs(tmp_path))


def _briefs(root: Path) -> list[str]:
    """Each staged brief's text, from the batch file when the stage deferred it."""
    manifest = json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))
    batch = root / "scratch" / "warp" / "r1" / "briefs.batch.jsonl"
    deferred = {}
    if batch.is_file():
        deferred = {e["path"]: e["text"] for e in map(json.loads, batch.read_text(encoding="utf-8").splitlines())}
    return [
        deferred.get(r["brief_path"]) or (root / r["brief_path"]).read_text(encoding="utf-8") for r in manifest["rows"]
    ]


RELAY = "Keep the fence. Stop after\nthe plan. Then stop_after: \"plan\" holds."


def _with_wording(tmp_path: Path, **kwargs) -> str:
    sha = _repo(tmp_path, body="Halt at the plan when the parser fails.", **kwargs)
    record = record_dir(tmp_path, "r1")
    (record / "relayed-ask.md").write_text(RELAY, encoding="utf-8")
    (record / "ask.md").write_text("Park after the plan.", encoding="utf-8")
    return sha


@pytest.mark.parametrize("lazy", [False, True])
def test_a_scope_approval_replaces_the_run_direction_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lazy: bool
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    if lazy:
        monkeypatch.setattr(ask_stage, "LAZY_BRIEFS_ABOVE_ROWS", 0)
    sha = _with_wording(tmp_path)
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply
    line = f"Plan stop lifted by scope approval ap-1 for plan sha256 {sha}; only the rows staged here may run."
    [brief] = _briefs(tmp_path)
    assert line in brief and "stop_after" not in brief and "Stop after" not in brief
    assert "> Keep the fence. " + line in brief
    assert "> Park after the plan." in brief and "Halt at the plan when the parser fails." in brief
    receipt = _receipt(tmp_path)
    assert receipt["plan_stop_replaced"] == ["Stop after the plan.", 'Then stop_after: "plan" holds.']
    assert receipt["plan_stop_kept"] == ["Park after the plan.", "Halt at the plan when the parser fails."]


def test_an_approved_plan_without_scope_approval_keeps_the_wording(tmp_path: Path) -> None:
    sha = _with_wording(tmp_path, status="approved", approval=None)
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    assert reply.get("ok") is True, reply
    [brief] = _briefs(tmp_path)
    assert "stop_after: \"plan\"" in brief and "Plan stop lifted" not in brief
    assert _receipt(tmp_path)["scope_approval"] is None


def _all_bytes(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.name != "notes.jsonl" and not p.name.endswith(".lock")}


@pytest.mark.parametrize("staged_before", [False, True])
def test_a_failed_receipt_write_puts_every_run_file_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged_before: bool
) -> None:
    sha = _with_wording(tmp_path)
    if staged_before:
        assert op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha}).get("ok") is True
        [brief] = list((tmp_path / "scratch" / "warp" / "r1" / "briefs").glob("*.md"))
        brief.write_bytes(b"the earlier brief\n")
    before = _all_bytes(tmp_path)
    real = op.atomic_write_bytes
    failed = []

    def fail_receipt(path, data, **kwargs):
        if Path(path).name == "bound-stage-receipt.json" and not failed:
            failed.append(path)
            raise OSError("disk full")
        real(path, data, **kwargs)

    monkeypatch.setattr(op, "atomic_write_bytes", fail_receipt)
    with pytest.raises(OSError):
        op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha})
    after = _all_bytes(tmp_path)
    run_files = ("state/warp/r1/", "scratch/warp/r1/", "docs/plans/")
    changed = {k for k in {*before, *after} if before.get(k) != after.get(k)}
    assert failed and not {k for k in changed if k.startswith(run_files)}, changed


def test_a_crlf_plan_checked_out_as_lf_still_stages(tmp_path: Path) -> None:
    _repo(tmp_path)
    plan, bind = tmp_path / PLAN, record_dir(tmp_path, "r1") / "plan-bind.json"
    pinned = hashlib.sha256(plan.read_bytes().replace(b"\n", b"\r\n")).hexdigest()
    bind.write_text(json.dumps({**json.loads(bind.read_text(encoding="utf-8")), "plan_sha256": pinned}), encoding="utf-8")
    reply = op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": pinned})
    assert reply.get("ok") is True, reply


def test_a_halt_after_the_bound_stage_names_the_bound_plan(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    sha = _repo(tmp_path)
    record = record_dir(tmp_path, "r1")
    halted_run.write_halt_marker(record, halted="parked", sizing_rel=SIZING, plan_rel="docs/plans/2026-12/old.md")
    assert op.stage_bound(tmp_path, {"run_id": "r1", "plan_sha256": sha}).get("ok") is True
    halted_run.write_halt_marker(record, halted="review_blocked", sizing_rel=SIZING)
    assert json.loads((record / "halted.json").read_text(encoding="utf-8"))["plan"] == PLAN


def test_a_brief_without_wording_gets_the_line_once_when_a_live_text_holds_it() -> None:
    out, replaced, kept = op.rewrite_brief("plain brief\n", "LINE", True)
    assert out.count("LINE") == 1 and replaced == [] and kept == []
    assert op.rewrite_brief("plain brief\n", "LINE", False)[0] == "plain brief\n"


@pytest.mark.parametrize("sentence", [
    "Pass stop_after=plan.", 'Pass stop_after: "plan".', "Stop after the plan.", "Park at the plan.",
    "Halt the run at or after the plan.", "The run is plan-only.", "This is a plan-only run.",
])
def test_each_plan_stop_form_is_matched(sentence: str) -> None:
    assert op.names_plan_stop(sentence)


@pytest.mark.parametrize("sentence", [
    "stop after the plan-tasks parser fails", "Stop after planning.", "Touch the plan only.", "stop_after=clear",
])
def test_other_wording_is_not_a_plan_stop(sentence: str) -> None:
    assert not op.names_plan_stop(sentence)
