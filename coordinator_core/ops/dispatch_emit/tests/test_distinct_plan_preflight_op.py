"""`dispatch.preflight_distinct_plan` reports on a sha-pinned off-tree draft and writes nothing."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit import distinct_plan_preflight_op as op

RUN = "warp-fixture-20260101T000000-aaaaaa"
SIZING = "state/sizings/2026-01/2026-01-01-fixture-aaaaaa.yaml"
OLD_PLAN = "docs/plans/2026-01/plan.md"

DRAFT = f"""---
title: t
created: 2026-01-02
status: draft
sizing_object: {SIZING}
---

## Tasks

```yaml plan-tasks
- id: C1
  title: old one
  disposition: voided
- id: C2
  title: old two
  disposition: voided
- id: C4
  title: build
  disposition: open
  writes: [a.py, b.py, c.py]
- id: C3
  title: prove
  disposition: open
  writes: [d.py]
  depends_on:
  - chunk: C4
    gate_kind: output-consumption-runtime
  body: |
    evidence_ids:
EVIDENCE```
""".replace("EVIDENCE", "".join(f"    - E-{n}\n" for n in range(1, 18)))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    record = root / "state" / "warp" / RUN
    _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(root / "scratch" / "warp" / "keep.txt", "k")
    _write(root / OLD_PLAN, "old\n")
    _write(
        root / SIZING,
        f"schema: sizing-object\nname: fixture\nplan: {OLD_PLAN}\nrequirement_register:\n  rows:\n"
        "  - id: R1\n    source_text: first\n    anchor: relayed\n    surface: internal\n"
        "    status: open\n    claimed_by: []\n",
    )
    _write(record / "run.json", json.dumps({"sizing_rel": SIZING}))
    _write(record / "halted.json", json.dumps(
        {"status": "halted", "halted": "parked", "sizing_rel": SIZING, "plan": OLD_PLAN}))
    _write(record / "resume.json", json.dumps({"resume_plan_rel": OLD_PLAN}))
    _write(record / "manifest.json", json.dumps({"plan_path": "docs/plans/2026-01/stale.md"}))
    _write(record / "notes.jsonl", json.dumps({"note": "keep the originals", "at": "2026-01-01T00:00:00Z"}) + "\n")
    return root


def _draft(root: Path, text: str = DRAFT) -> tuple[Path, str]:
    source = root.parent / "outside" / "plan.md"
    _write(source, text)
    return source, hashlib.sha256(source.read_bytes()).hexdigest()


def _tree(root: Path) -> dict:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
        for p in root.rglob("*")
    }


def _call(root: Path, source: Path, sha: str, run_id: str = RUN) -> dict:
    before = _tree(root)
    reply = op.preflight(root, {"run_id": run_id, "draft_path": str(source), "plan_sha256": sha})
    assert _tree(root) == before
    return reply


def test_ok_reply_reports_the_draft_and_leaves_the_tree_unchanged(repo):
    source, sha = _draft(repo)
    reply = _call(repo, source, sha)
    assert reply["ok"] is True, reply
    assert reply["plan"] == {
        "source_path": str(source), "sha256": sha, "status": "draft",
        "would_bind_to": f"docs/plans/2026-01/plan-{sha[:12]}.md",
    }
    assert reply["current_plan"] == {
        "sizing": OLD_PLAN, "halted": OLD_PLAN, "resume": OLD_PLAN, "manifest": "docs/plans/2026-01/stale.md",
    }
    assert reply["dispatchable_rows"] == ["C4"]
    assert reply["writes"]["union"] == ["a.py", "b.py", "c.py"]
    assert [r["id"] for r in reply["retired_rows"]] == ["C1", "C2"]
    assert [(r["id"], r["waits_on"]) for r in reply["waiting_rows"]] == [("C3", ["C4"])]
    assert reply["owed_evidence"]["C3"]["ids"] == [f"E-{n}" for n in range(1, 18)]
    assert reply["carried"]["chain"] == [RUN]
    assert [(r["kind"], r["text"]) for r in reply["carried"]["revisions"]] == [
        ("note", "keep the originals"), ("register_row", "first")]
    assert [b["name"] for b in reply["bind_blockers"]] == ["scope-approval-missing"]
    assert reply["next"].startswith("coordinator-invoke dispatch.bind_distinct_plan ")
    assert "scope_approval_id" in reply["next"]


def test_pm_verbatims_are_listed_unless_their_turn_is_unrelated(repo):
    sizing = repo / SIZING
    sizing.write_bytes(sizing.read_bytes() + (
        b"  unrelated_turns:\n  - turn: 2\n    reason: other\n"
        b"pm_verbatims:\n- turn: 1\n  text: keep it\n- turn: 2\n  text: lunch\n"
    ))
    source, sha = _draft(repo)
    reply = _call(repo, source, sha)
    assert [r["text"] for r in reply["carried"]["revisions"] if r["kind"] == "pm_verbatim"] == ["keep it"]


def test_changed_draft_sha_is_refused_and_nothing_written(repo):
    source, sha = _draft(repo)
    source.write_bytes(source.read_bytes() + b" ")
    reply = _call(repo, source, sha)
    assert reply["ok"] is False and sha in reply["refusal"]


def test_blocked_run_still_reports_and_writes_nothing(repo):
    source, sha = _draft(repo)
    reply = _call(repo, source, sha, run_id="run-absent")
    assert reply["ok"] is True
    assert "run-not-halted" in [b["name"] for b in reply["bind_blockers"]]


def test_undated_draft_has_null_rows_and_names_the_blocker(repo):
    source, sha = _draft(repo, DRAFT.replace("created: 2026-01-02\n", ""))
    reply = _call(repo, source, sha)
    assert reply["plan"]["would_bind_to"] is None and reply["dispatchable_rows"] is None
    assert "draft-undated" in [b["name"] for b in reply["bind_blockers"]]


STAGEABLE = DRAFT.replace(
    f"sizing_object: {SIZING}\n",
    f"sizing_object: {SIZING}\nregister_claims:\n  sizing: {SIZING}\n  rows: [R1]\n",
).replace("  writes:", "  change_kind: code-edit\n  surface: a.py\n  writes:").replace(
    "  writes: [a.py, b.py, c.py]\n", "  writes: [a.py, b.py, c.py]\n  register_rows: [R1]\n")


@pytest.fixture()
def temp_dirs(monkeypatch) -> list[Path]:
    made: list[Path] = []
    real = tempfile.TemporaryDirectory

    def record(*args, **kwargs):
        made_dir = real(*args, **kwargs)
        made.append(Path(made_dir.name))
        return made_dir

    monkeypatch.setattr(op.tempfile, "TemporaryDirectory", record)
    return made


def test_stage_view_holds_the_rendered_dispatchable_rows(repo, temp_dirs):
    source, sha = _draft(repo, STAGEABLE)
    reply = _call(repo, source, sha)
    view = reply["stage_view"]
    assert view["refusal"] is None, view
    assert [(r["row_id"], r["register_rows"]) for r in view["rows"]] == [("C4", ["R1"])]
    assert set(view["rows"][0]) == {"row_id", "register_rows", "brief_sha256"}
    assert len(view["rows"][0]["brief_sha256"]) == 64
    assert view["renderer"]["module"] == "coordinator_core.ops.dispatch_emit.ask_stage"
    assert reply["pending_carry"] == []
    assert temp_dirs and not any(d.exists() for d in temp_dirs)
    assert str(temp_dirs[0]) not in json.dumps(reply)
    assert _call(repo, source, sha)["stage_view"] == view


def test_render_refusal_stays_in_stage_view_and_removes_the_temp_dir(repo, temp_dirs, monkeypatch):
    def refuse(mirror, **_kwargs):
        raise ask_stage.AskStageError(f"no stage of {mirror.as_posix()}/x")

    monkeypatch.setattr(ask_stage, "stage", refuse)
    source, sha = _draft(repo, STAGEABLE)
    reply = _call(repo, source, sha)
    assert reply["ok"] is True
    assert reply["stage_view"]["rows"] == []
    assert reply["stage_view"]["refusal"] == f"no stage of {repo.as_posix()}/x"
    assert temp_dirs and not any(d.exists() for d in temp_dirs)


def test_raising_render_removes_the_temp_dir(repo, temp_dirs, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ask_stage, "stage", boom)
    source, sha = _draft(repo, STAGEABLE)
    before = _tree(repo)
    with pytest.raises(RuntimeError):
        op.preflight(repo, {"run_id": RUN, "draft_path": str(source), "plan_sha256": sha})
    assert _tree(repo) == before
    assert temp_dirs and not any(d.exists() for d in temp_dirs)


def test_successor_revisions_are_pending_carry(repo):
    successor = repo / "state" / "warp" / "warp-fixture-20260102T000000-bbbbbb"
    _write(repo / "state" / "warp" / RUN / "run.json", json.dumps({"sizing_rel": SIZING, "continued_by": successor.name}))
    _write(successor / "run.json", json.dumps({"sizing_rel": SIZING, "resumed_from": RUN}))
    _write(successor / "notes.jsonl", json.dumps({"note": "newer", "at": "2026-01-02T00:00:00Z"}) + "\n")
    source, sha = _draft(repo, STAGEABLE)
    reply = _call(repo, source, sha)
    assert [p["origin"] for p in reply["pending_carry"]] == [successor.name]


def test_no_readable_rows_means_no_stage_view(repo):
    source, sha = _draft(repo, DRAFT.replace("created: 2026-01-02\n", ""))
    assert _call(repo, source, sha)["stage_view"] is None


def test_registered_handler_resolves_the_main_worktree(repo):
    source, sha = _draft(repo)
    reply = op._handler({"run_id": RUN, "draft_path": str(source), "plan_sha256": sha}, repo / ".git")
    assert reply["ok"] is True, reply
    assert op._handler({}, None)["ok"] is False
