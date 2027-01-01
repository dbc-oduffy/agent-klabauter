"""closure_recovery.closure_evidence reads positive landed evidence for a halted run."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, closure_recovery as cr
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

RUN = "ask-20200101T000000-abc123"
PRED = "ask-20200101T000000-def456"
PLAN = "docs/plans/p.md"


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _plan(root: Path, *, gate: str = "", rows: str = "") -> None:
    front = f"external_gate:\n{gate}" if gate else ""
    _write(
        root, PLAN,
        f"---\ntitle: p\n{front}---\n\n## Tasks\n\n```yaml plan-tasks\n{rows or '[]'}\n```\n",
    )


def test_run_with_no_evidence_is_empty(tmp_path: Path) -> None:
    ev = cr.closure_evidence(tmp_path, RUN)
    assert dataclasses.is_dataclass(ev)
    assert (ev.em_notes, ev.cleared_gate_receipts, ev.landed_predecessors, ev.landed_rows) == ((), (), (), ())
    with pytest.raises(dataclasses.FrozenInstanceError):
        ev.em_notes = ("x",)  # type: ignore[misc]


def test_unsafe_run_id_is_empty(tmp_path: Path) -> None:
    assert cr.closure_evidence(tmp_path, "../escape") == cr.ClosureEvidence()


def test_em_notes_read_every_line_and_skip_junk(tmp_path: Path) -> None:
    _write(
        tmp_path, f"state/warp/{RUN}/notes.jsonl",
        json.dumps({"note": "first", "at": "t"}) + "\nnot json\n" + json.dumps({"note": "second"}) + "\n",
    )
    assert cr.closure_evidence(tmp_path, RUN).em_notes == ("first", "second")


def test_gate_cleared_only_when_receipt_exists(tmp_path: Path) -> None:
    gate = {"owner_repo": "x", "closure_key": "doe-mise-i21-landed", "cleared": False}
    assert cr.gate_cleared_by_receipt(gate, tmp_path) is False
    _write(tmp_path, ".coordinator-local/memo-outbox/sent/doe-mise-i21-landed.md", "sent")
    assert cr.gate_cleared_by_receipt(gate, tmp_path) is True
    assert cr.gate_cleared_by_receipt({"receipt": ".coordinator-local/memo-outbox/sent/doe-mise-i21-landed.md"}, tmp_path)
    assert cr.gate_cleared_by_receipt({"condition": "no slug named"}, tmp_path) is False
    assert cr.gate_cleared_by_receipt({"closure_key": "../../etc/passwd"}, tmp_path) is False


def test_plan_gate_receipts_reach_evidence(tmp_path: Path) -> None:
    _plan(tmp_path, gate="- closure_key: slug-one\n- closure_key: slug-two\n")
    _write(tmp_path, f"state/warp/{RUN}/resume.json", json.dumps({"resume_plan_rel": PLAN}))
    _write(tmp_path, ".coordinator-local/memo-outbox/sent/slug-one.md", "sent")
    assert cr.closure_evidence(tmp_path, RUN).cleared_gate_receipts == ("slug-one",)


def test_landed_rows_come_from_coded_spine_rows(tmp_path: Path) -> None:
    _plan(
        tmp_path,
        rows="- {id: C1, disposition: coded, disposition_ref: abc1234}\n- {id: C2, disposition: open}\n",
    )
    _write(tmp_path, f"state/warp/{RUN}/resume.json", json.dumps({"resume_plan_rel": PLAN}))
    assert cr.rows_landed_at(tmp_path, RUN) == {"C1": "abc1234"}
    assert cr.closure_evidence(tmp_path, RUN).landed_rows == (("C1", "abc1234"),)


def test_owed_rows_drops_landed_and_never_narrows_to_named_rows() -> None:
    ev = cr.ClosureEvidence(landed_rows=(("C1", "abc1234"),))
    assert cr.owed_rows(ev, ["C1", "C2", "C3"]) == ("C2", "C3")
    named = cr.ClosureEvidence(em_notes=("Finish C3 only.",), landed_rows=(("C1", "abc1234"),))
    assert cr.owed_rows(named, ["C1", "C2", "C3"]) == ("C2", "C3")
    unrelated = cr.ClosureEvidence(em_notes=("make test_x green",))
    assert cr.owed_rows(unrelated, ["C2"]) == ("C2",)


@pytest.mark.spawns_process
def test_predecessor_landed_needs_marker_and_ancestry(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _write(tmp_path, "a.txt", "a")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-q", "-m", "a")
    head = _git(tmp_path, "rev-parse", "HEAD")
    assert cr.predecessor_landed(tmp_path, PRED) is None
    _write(tmp_path, f"state/warp/{PRED}/halted.json", json.dumps({"status": "landed", "sha": head}))
    assert cr.predecessor_landed(tmp_path, PRED) is None
    other = "ask-20200101T000000-0a1b2c"
    _write(tmp_path, f"state/warp/{other}/halted.json", json.dumps({"status": "landed", "sha": "1" * 40}))
    _git(tmp_path, "add", "state")
    _git(tmp_path, "commit", "-q", "-m", "markers")
    assert cr.predecessor_landed(tmp_path, PRED) == head
    assert cr.predecessor_landed(tmp_path, other) is None


def test_chain_predecessor_recorded_landed_reaches_evidence(tmp_path: Path) -> None:
    parent = {
        "schema": "ask-parent", "version": 1, "parent_id": "ask-parent-20200101T000000-012328",
        "confirm_split": False,
        "runs": [
            {"run_id": PRED, "label": "a", "after": [], "slice_sizing": "state/sizings/a.yaml", "status": "ready"},
            {"run_id": RUN, "label": "b", "after": [PRED], "slice_sizing": "state/sizings/b.yaml", "status": "after"},
        ],
    }
    _write(tmp_path, f"state/warp/{RUN}/parent.json", json.dumps(parent))
    assert cr.closure_evidence(tmp_path, RUN).landed_predecessors == ()
    _write(tmp_path, f"state/warp/{PRED}/halted.json", json.dumps({"status": "landed", "sha": "abc1234"}))
    assert cr.closure_evidence(tmp_path, RUN).landed_predecessors == (PRED,)


def test_ask_gate_reexports_run_landed_sha(tmp_path: Path) -> None:
    _write(tmp_path, f"state/warp/{PRED}/halted.json", json.dumps({"status": "landed", "sha": "abc1234"}))
    assert ask_gate._run_landed_sha(tmp_path, PRED) == "abc1234" == cr.run_landed_sha(tmp_path, PRED)
    assert ask_gate._run_landed_sha(tmp_path, RUN) is None


def test_predecessor_landed_ignores_a_sizing_that_still_says_routed(tmp_path: Path) -> None:
    _write(tmp_path, f"state/warp/{PRED}/halted.json", json.dumps({"status": "landed", "halted": "commit", "sha": "abc1234"}))
    _write(tmp_path, f"state/warp/{PRED}/run-outcome.json", json.dumps({"criterion": {"status": "met"}}))
    _write(tmp_path, "state/sizings/pred.yaml", "status: routed\n")
    parent = {
        "schema": "ask-parent", "version": 1, "parent_id": "ask-parent-20200101T000000-012328",
        "confirm_split": False,
        "runs": [
            {"run_id": PRED, "label": "a", "after": [], "slice_sizing": "state/sizings/pred.yaml", "status": "ready"},
            {"run_id": RUN, "label": "b", "after": [PRED], "slice_sizing": "state/sizings/b.yaml", "status": "after"},
        ],
    }
    _write(tmp_path, f"state/warp/{RUN}/parent.json", json.dumps(parent))
    assert cr.closure_evidence(tmp_path, RUN).landed_predecessors == (PRED,)


def test_rows_already_landed_are_credited_and_only_the_owed_row_remains(tmp_path: Path) -> None:
    _plan(
        tmp_path,
        rows="- {id: C1, disposition: coded, disposition_ref: abc1234}\n"
        "- {id: C3, disposition: delivered_elsewhere, disposition_ref: def5678}\n- {id: C2, disposition: open}\n",
    )
    _write(tmp_path, f"state/warp/{RUN}/resume.json", json.dumps({"resume_plan_rel": PLAN}))
    ev = cr.closure_evidence(tmp_path, RUN)
    assert dict(ev.landed_rows) == {"C1": "abc1234", "C3": "def5678"}
    assert cr.owed_rows(ev, ["C1", "C2", "C3"]) == ("C2",)
