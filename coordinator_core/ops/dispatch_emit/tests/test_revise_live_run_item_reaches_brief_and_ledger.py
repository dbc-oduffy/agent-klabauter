"""workflow.revise at default params on a live staged run: the minted row reaches the run's brief view
(`requirements.md`) and the staged manifest's `ledger_item_ids`, or the reply names the gap while the late-row leg or a refire carries it."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo
from coordinator_core.ops.dispatch_emit.tests.test_plain_resume_refire_stages_current_rows import PLAN_REL

RUN = "ask-20261210T000000-9c5945"
NOTE = "also pin the reply shape for the live-run revise"
WRITES = ["pkg/C1.py"]


def _plan(repo):
    (repo / PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN_REL).write_text(
        f"---\nsizing_object: {REL}\n---\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: TC1\n  disposition: open\n  change_kind: code-edit\n  surface: pkg/C1.py\n"
        "  writes:\n    - pkg/C1.py\n  register_rows: [\"R1\"]\n```\n",
        encoding="utf-8", newline="\n",
    )


@pytest.fixture
def repo(_bare_repo, monkeypatch):
    (_bare_repo / ".git").mkdir()
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    _put(_bare_repo, tshirt="M", route="plan", accepted=ACCEPTED, plan=PLAN_REL)
    rl.start(_bare_repo, RUN)
    rl.bind(_bare_repo, RUN, REL, ask_text="the first ask")
    return _bare_repo


def _staged_live_run_revised(repo):
    _plan(repo)
    reply = ask_stage._handler({"run_id": RUN, "plan_path": PLAN_REL, "writes": WRITES, "commit_sizing_path": REL}, repo)
    assert reply.get("manifest_handle"), reply
    out = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=repo)
    manifest = json.loads((record_dir(repo, RUN) / "manifest.json").read_text(encoding="utf-8"))
    view = (record_dir(repo, RUN) / "requirements.md").read_text(encoding="utf-8")
    return out, manifest, view


def test_a_live_staged_revise_names_the_row_missing_from_the_staged_ledger_and_still_applies_it(repo):
    out, manifest, view = _staged_live_run_revised(repo)
    item = out["item"]
    assert item not in manifest["ledger_item_ids"]
    assert out["not_in_staged_ledger"] == [item]
    assert "ledger_item_ids" in out["note"]
    assert f"row {item}" in out["applied"]
    assert out["refused"] == []
    assert item in view


def test_a_live_run_with_no_staged_manifest_names_no_missing_ledger_row(repo):
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase

    stamp_plan_phase(repo, RUN)
    out = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=repo)
    assert out["run_live"] is True and out["item"] and "not_in_staged_ledger" not in out
