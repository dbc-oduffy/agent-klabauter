"""Seeds a scratch repo with a run whose `halted.json` is in one of the stranded shapes; `python -m ... <root> <shape>` seeds from the CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BASE = "a" * 40
SHAPES = (
    "superseded-no-evidence",
    "superseded-self-successor",
    "status-absent-run-failed",
    "resumed-stale-owner",
)


def _seed_sizing(root: Path) -> None:
    (root / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (root / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _rewrite(rd: Path, edit) -> None:
    path = rd / halted_run.HALTED_FILE
    marker = json.loads(path.read_text(encoding="utf-8"))
    edit(marker)
    path.write_text(json.dumps(marker, indent=2), encoding="utf-8")


def seed(root, shape: str) -> str:
    """Write the sizing and a run of `shape` under `root`; return the run id."""
    if shape not in SHAPES:
        raise ValueError(f"unknown shape {shape!r}; one of {', '.join(SHAPES)}")
    base = Path(root)
    (base / ".git").mkdir(exist_ok=True)
    _seed_sizing(base)
    rd = record_dir(base, RUN)
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=REL, run_base_sha=BASE)
    stage = {"stage": "halted"}
    if shape == "superseded-no-evidence":
        _rewrite(rd, lambda m: m.update(status=halted_run.STATUS_SUPERSEDED))
    elif shape == "superseded-self-successor":
        evidence = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "2026-12-10T00:00:00Z", "kept_credit": False,
                    "prior_status": "halted", "successor": RUN}
        _rewrite(rd, lambda m: m.update(status=halted_run.STATUS_SUPERSEDED, **{halted_run.SUPERSEDED_EVIDENCE_FIELD: evidence}))
    elif shape == "status-absent-run-failed":
        _rewrite(rd, lambda m: m.pop("status", None))
    else:
        assert halted_run.mark_resumed(rd)
        stage = {"stage": "executing", "session_id": "stale-owner-session-gone", "staged_at": "2026-12-10T00:00:00Z"}
    (rd / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    return RUN


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"usage: _stranded_run_fixture.py <root> <shape>  (shapes: {', '.join(SHAPES)})")
    print(seed(sys.argv[1], sys.argv[2]))
