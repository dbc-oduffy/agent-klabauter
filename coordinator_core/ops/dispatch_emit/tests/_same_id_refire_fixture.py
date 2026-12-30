"""A run parked after plan, and the same-ID sizing refire (`fire:false`) that wedged it.

`parked_run` builds the parked state on disk; `same_id_refire` drives the halted-run refire branch of the
sizing hook with the launcher stubbed, then the requirements start the launcher's child runs, and returns what
each recovery reader sees afterwards.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_staged_prompts, halted_run, op
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_PARKED, record_dir, write_run_stage_at, write_stop_after_marker,
)
from coordinator_core.win_portability import no_console_creationflags

TAG = "samid"
SIZING = f"state/sizings/2026-12-17-{TAG}.yaml"
PLAN = f"docs/plans/2026-12/2026-12-17-{TAG}.md"
RUN = f"warp-2026-12-17-{TAG}-20261217T000501-575809"
PARENT_RUN = f"warp-2026-12-16-{TAG}-20261216T000000-37c570"
CHAIN_PARENT = "ask-20261216T000000-aaaaaa"
SESSION = "11111111-2222-3333-4444-555555555555"
BODIES = {
    "plan": "plan stage body\n",
    "review-reverify": "review reverify body, the pinned original\n",
}


@dataclass(frozen=True)
class Parked:
    """The parked run: its repo, ids and record dir, and the staged-body hashes pinned before any refire."""

    repo: Path
    run_id: str
    sizing_rel: str
    plan_rel: str
    rd: Path
    manifest: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Refired:
    """What a same-ID refire left: the hook envelope, the launcher children it minted and the ask_ctx its child ran."""

    envelope: dict
    children: list
    ask_ctx: dict


def _git(repo: Path, *argv: str) -> None:
    git_setup.run(["git", *argv], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())


def parked_run(repo: Path) -> Parked:
    """Build, under `repo`, a run parked after plan (inherited `stop_after: plan`) with its plan and lineage recorded.

    `halted.json` reads `halted: parked`, `stop-after.json` is live, the staged prompts (incl. `review-reverify`) are
    published through `ask_staged_prompts.publish_bodies`, and `run.json` carries `resumed_from` and `chain_parent`."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    (repo / PLAN).parent.mkdir(parents=True, exist_ok=True)
    tasks = "- id: C1\n  title: TC1\n  disposition: open\n  writes:\n    - some/C1.py\n"
    (repo / PLAN).write_text(
        f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{tasks}```\n", encoding="utf-8", newline="\n"
    )
    (repo / "some").mkdir(exist_ok=True)
    (repo / "some" / "C1.py").write_text("x = 1\n", encoding="utf-8")
    doc = {
        "schema": "sizing-object", "name": TAG, "intent": "exercise a same-id refire of a parked run",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized", "plan": PLAN,
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": f"dlv-{TAG}-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-17", "mode": "pm"}},
    }
    (repo / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    rd = record_dir(repo, RUN)
    record_dir(repo, CHAIN_PARENT).mkdir(parents=True, exist_ok=True)
    ledger.start(repo, RUN, resumed_from=PARENT_RUN, chain_parent=CHAIN_PARENT, session_id=SESSION)
    ledger.bind(repo, RUN, SIZING)
    manifest = ask_staged_prompts.publish_bodies(rd / ask_staged_prompts.PROMPTS_DIR, dict(BODIES))
    write_stop_after_marker(rd, "plan", "inherited from the parent run")
    halted_run.write_halt_marker(rd, halted=HALT_PARKED, sizing_rel=SIZING, plan_rel=PLAN)
    write_run_stage_at(rd, "halted", session_id=SESSION)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return Parked(repo, RUN, SIZING, PLAN, rd, manifest)


def marker(parked: Parked) -> dict:
    """The run's `halted.json` payload."""
    return json.loads((parked.rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def same_id_refire(repo: Path, run_id: str, *, sizing_rel: str = SIZING) -> Refired:
    """Drive the sizing hook's halted-run refire with its launch stubbed (nothing fires), then start the requirements
    of the ask_ctx the launcher's child builds for a rebound run: the witness sequence that wedged the run."""
    children: list = []

    def launch(root, parent_id, kids, session_id):
        children.extend(kids)
        script = Path(root) / "scratch" / f"{parent_id}.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("// launcher\n", encoding="utf-8")
        return script

    def emit(params, root):
        return {"path": str(Path(root) / "run.js"), "run_id": "r-new", "fire_args": {}}

    payload = {
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "cwd": str(repo), "session_id": SESSION,
        "transcript_path": str(repo / "t.jsonl"), "tool_use_id": "toolu_refire",
        "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": sizing_rel}},
    }
    envelope = hook.evaluate(payload, emit=emit, launch=launch)
    ask_ctx = {
        "root": repo, "run_id": run_id, "sizing_rel": sizing_rel, "rebound": True, "reserved_parent": None,
        "resumes_ask": None, "resumed_from": None, "stop_after": None, "chain_parent": None, "prompt": None,
        "inherited_base": None, "launcher_child": True,
    }
    op._start_requirements(ask_ctx, all_of_pm_ask=False)
    return Refired(envelope, children, ask_ctx)
