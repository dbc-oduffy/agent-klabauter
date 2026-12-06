"""requirements_ledger.is_installed_build_proof / proof_rows / late_rows: an EM-run installed-build proof row is no unstarted row."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261015T000000-abc123"
REL = "state/sizings/2026-10-15-proof.yaml"
PLAN_REL = "docs/plans/2026-10/2026-10-15-proof.md"

SPINE = """## Tasks

```yaml plan-tasks
- id: C1
  title: code
  register_rows: ["R1"]
  acceptance: python -m pytest x.py
- id: C2
  title: live proof
  em_run: true
  register_rows: ["R2"]
  acceptance: |
    check the statusline on the installed build
    coordinator-invoke statusline.read '{}'
```
"""


def test_classifier_true_for_installed_build_and_reinstall() -> None:
    assert rl.is_installed_build_proof({"em_run": True, "acceptance": "works on the installed build"})
    assert rl.is_installed_build_proof({"em_run": True, "acceptance": "after Reinstall it prints"})


def test_classifier_false_without_em_run_or_wording() -> None:
    assert not rl.is_installed_build_proof({"em_run": False, "acceptance": "on the installed build"})
    assert not rl.is_installed_build_proof({"acceptance": "on the installed build"})
    assert not rl.is_installed_build_proof({"em_run": True, "needs_slot": True, "acceptance": "run the UE test suite"})
    assert not rl.is_installed_build_proof({"em_run": True, "acceptance": None})


def test_act_is_a_post_commit_act() -> None:
    assert rl.INSTALLED_BUILD_PROOF_ACT == "installed_build_proof"
    assert rl.INSTALLED_BUILD_PROOF_ACT in rl.POST_COMMIT_ACTS
    assert rl.INSTALLED_BUILD_PROOF_ACT not in rl.CLOSE_DISCHARGED_ACTS


def test_proof_rows_carry_recheck_line_else_acceptance_text() -> None:
    rows = rl.proof_rows(SPINE)
    assert rows == [{"id": "C2", "register_rows": ["R2"], "recheck": "coordinator-invoke statusline.read '{}'"}]
    bare = SPINE.replace("    coordinator-invoke statusline.read '{}'\n", "")
    assert rl.proof_rows(bare)[0]["recheck"] == "check the statusline on the installed build"
    assert rl.proof_rows("no spine here") == []


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans" / "2026-10").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text("# plan\n\n" + SPINE, encoding="utf-8")
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "plan": PLAN_REL,
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path


def _ids(root: Path) -> list[str]:
    return [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]


def test_late_rows_skips_a_row_served_only_by_a_proof_row(root: Path) -> None:
    ids = _ids(root)
    assert "R2" in ids
    served_ids = [i for i in ids if i != "R2"]
    assert rl.late_rows(root, RUN, served=served_ids) == []


def test_late_rows_still_reports_a_row_no_proof_row_serves(root: Path) -> None:
    ids = _ids(root)
    other = rl._handler({"run_id": RUN, "verbatim": "second"}, repo_root=root)["item"]
    assert other not in {"R2"}
    assert other in rl.late_rows(root, RUN, served=ids)


def test_halt_unstarted_rows_writes_no_marker_for_a_proof_served_row(root: Path) -> None:
    ids = _ids(root)
    assert "R2" in ids
    served = [i for i in ids if i != "R2"]
    (record_dir(root, RUN) / "manifest.json").write_text(json.dumps({"ledger_item_ids": served}), encoding="utf-8")
    assert rl.halt_unstarted_rows(root, RUN, served) == []
    assert halted_run.read_strict(record_dir(root, RUN)) is None


def test_no_plan_resolvable_keeps_todays_behaviour(root: Path) -> None:
    (root / PLAN_REL).unlink()
    ids = _ids(root)
    assert rl.late_rows(root, RUN, served=[]) == ids


def test_negated_reinstall_phrase_is_not_an_installed_build_proof():
    from coordinator_core.ops.dispatch_emit.requirements_ledger import is_installed_build_proof

    assert not is_installed_build_proof({"em_run": True, "acceptance": "no reinstall needed"})
    assert not is_installed_build_proof({"em_run": True, "acceptance": "reinstall not required"})
    assert is_installed_build_proof({"em_run": True, "acceptance": "reinstall, then run the check"})
