"""engine_ask.submit {sizing} at default args after a real workflow.revise on the halted run resumes that run's
id and mints nothing; `fresh: true` mints a successor and the reply names the halted run as its predecessor."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._engine_ask_gates import PREDECESSOR_RUN_KEY, SUCCESSOR_RUN_KEY, predecessor_run, successor_run
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_record import HALTED_ID, PLAN_REL, SIZING_REL, _repo
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as fire_op

pytestmark = pytest.mark.complete

SESSION = "11111111-2222-3333-4444-555555555555"
MINTED_ID = "ask-20261208T043057-888e1b"

_PLAN = """---
title: p
created: 2026-10-29
deliverable_id: dlv-order-abc123
sizing_object: state/sizings/2026-10-29-resume-fixture.yaml
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: C2
  title: second
  change_kind: code-edit
  surface: pkg/b.py
  writes:
    - pkg/b.py
```
"""


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch):
    """Gates as an EM caller sees them; a minting emit and the fire call are recorded, never run. Every hook
    envelope the op's gates produce is kept in `envelopes`."""
    fired: list = []
    minted: list = []
    envelopes: list = []

    def mint(params, root):
        if str(params.get("launcher_id", "")).startswith("resume-") and not params.get("fresh"):
            script = Path(root) / "emitted.js"
            script.write_text("// resumed\n", encoding="utf-8")
            return {"path": str(script), "run_id": HALTED_ID, "fire_args": {}}
        minted.append(params)
        (Path(root) / RECORD_DIR_ROOT / MINTED_ID).mkdir(parents=True, exist_ok=True)
        script = Path(root) / "emitted.js"
        script.write_text("// emitted\n", encoding="utf-8")
        return {"path": str(script), "run_id": MINTED_ID, "fire_args": {}}

    real_evaluate = hook.evaluate

    def spy(payload, **kw):
        env = real_evaluate(payload, **kw)
        envelopes.append(env)
        return env

    for name in ("COORDINATOR_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    for name in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {"CLAUDECODE": "1"}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: True)
    monkeypatch.setattr(hook, "_default_emit", mint)
    monkeypatch.setattr(hook, "_EMIT_HAND_OFF", lambda root, params, run_id: True)
    monkeypatch.setattr(hook, "evaluate", spy)
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, cwd: fired.append(params) or {"fire_id": "f1", "run_id": params.get("run_id")})
    return fired, minted, envelopes


@pytest.fixture
def root(tmp_path: Path, stubs: tuple) -> Path:
    repo = _repo(tmp_path, record=False)
    (repo / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    doc = {
        "schema": "sizing-object", "name": "refire fixture", "intent": "revise then refire", "plan": PLAN_REL,
        "estimate": {"tshirt": "M", "provisional": True}, "route": "plan", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-order-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-01", "mode": "pm"}},
    }
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    rl.start(repo, HALTED_ID)
    rl.bind(repo, HALTED_ID, SIZING_REL)
    return repo


def _submit_sizing(root: Path, **extra) -> dict:
    params = {
        "sizing": SIZING_REL, "session_id": SESSION, "caller": "claude-em", "cwd": str(root),
        "executor": "headless", **extra,
    }
    return op._engine_ask_submit(params, root)


def _record_mint(monkeypatch: pytest.MonkeyPatch, minted: list) -> None:
    """A successor mint is recorded and answers `MINTED_ID`; the hand-off is already stubbed."""

    def mint_only(params, root):
        minted.append(params)
        (Path(root) / RECORD_DIR_ROOT / MINTED_ID).mkdir(parents=True, exist_ok=True)
        return {"ok": True, "run_id": MINTED_ID}

    monkeypatch.setattr(hook, "_mint_run", mint_only)


def _record_dirs(root: Path) -> set[str]:
    base = root / RECORD_DIR_ROOT
    return {p.name for p in base.iterdir()} if base.is_dir() else set()


def _revise(root: Path, **params) -> None:
    reply = rl._handler({"run_id": HALTED_ID, **params}, repo_root=root)
    assert reply.get("ok") is True, reply


@pytest.mark.parametrize(
    "revision",
    [
        {"order_rows": ["C2"]},
        {"note": "a note that adds no row and leaves the register alone"},
        {"verbatim": "also keep the second row small"},
    ],
    ids=["order_rows", "note-only", "verbatim-row"],
)
def test_revise_then_sizing_refire_resumes_the_halted_run_id(root: Path, stubs, revision) -> None:
    _, minted, envelopes = stubs
    _revise(root, **revision)
    before = _record_dirs(root)
    reply = _submit_sizing(root)
    assert "refused" not in reply, reply
    assert reply["run_id"] == HALTED_ID
    assert minted == []
    assert _record_dirs(root) == before
    hso = envelopes[-1]["hookSpecificOutput"]
    assert successor_run(hso) == HALTED_ID
    assert PREDECESSOR_RUN_KEY not in hso


def test_engine_swap_after_revise_mints_a_successor_and_names_the_halted_run(root: Path, stubs, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit import halted_run

    _, minted, envelopes = stubs
    rd = root / RECORD_DIR_ROOT / HALTED_ID
    marker = halted_run._read(rd)
    marker[halted_run.HALT_ENGINE_FIELD] = "c" * 40
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(hrr, "engine_sha", lambda: "d" * 40)
    _record_mint(monkeypatch, minted)
    _revise(root, order_rows=["C2"])
    reply = _submit_sizing(root)
    assert "refused" not in reply, reply
    assert len(minted) == 1
    hso = envelopes[-1]["hookSpecificOutput"]
    assert successor_run(hso) == MINTED_ID != HALTED_ID
    assert predecessor_run(hso) == HALTED_ID


def test_fresh_sizing_refire_mints_a_successor_and_names_the_halted_run(root: Path, stubs, monkeypatch) -> None:
    _, minted, envelopes = stubs
    _record_mint(monkeypatch, minted)
    _revise(root, order_rows=["C2"])
    reply = _submit_sizing(root, fresh=True)
    assert "refused" not in reply, reply
    assert len(minted) == 1
    hso = envelopes[-1]["hookSpecificOutput"]
    assert successor_run(hso) == MINTED_ID != HALTED_ID
    assert predecessor_run(hso) == HALTED_ID
    assert SUCCESSOR_RUN_KEY in hso
