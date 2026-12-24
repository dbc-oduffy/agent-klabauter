"""Replay a recovery refire whose submit reply only emitted a resume script, through `drain.run` (the warm tick's callee).

Scenario 1 seeds a tmp repo with a `recovery_event` spool entry carrying no `resume_run_id` and a predecessor run dir,
then drains it with an evaluate stub that answers "emitted resume-script.workflow.mjs"; prints
`recovery_resume_script: minted <predecessor>` (or `refused_named_no_run`). Scenario 2 drains a plain entry whose reply
names no run `NAMED_NO_RUN_CAP` times, advancing `now` past each backoff; prints `named_no_run_cap: withdrawn after <n>`
with the notice's run and remedy (or `unbounded`). Exit 0 only when both resolve."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

SIZING = "state/sizings/2026-12/2026-12-16-spool-recovery-resume-resolves-run-a4ab47.yaml"
PREDECESSOR = "ask-20261216T024943-448653"
RESUME_REASON = "Engine submission: emitted resume-script.workflow.mjs this call."
SETTLED_S = 10_000.0


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _payload(tool_use_id: str, args: dict) -> bytes:
    return json.dumps({
        "session_id": "s", "tool_use_id": tool_use_id, "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": args},
    }).encode("utf-8")


def _seed_repo(root: Path) -> None:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    _write(root / SIZING, "schema: sizing-object\nname: replay\nintent: replay\n")


def _spool(root: Path, tool_use_id: str, args: dict, header_extra: dict | None = None) -> str:
    from coordinator_core.ask_spool import record

    sid, created = record.spool_ask(
        str(root), _payload(tool_use_id, args), session_id="s", tool_use_id=tool_use_id,
        reason="engine_unreachable", header_extra=header_extra,
    )
    assert created
    return sid


def _capture_notices() -> tuple[list, Any]:
    from coordinator_core.ask_spool import drain

    notices: list = []
    real = drain._notify

    def capture(repo_root: str, header: dict, fields: dict) -> bool:
        notices.append(dict(fields))
        return real(repo_root, header, fields)

    return notices, capture


def replay_resume_script(root: Path) -> dict:
    """Drain a recovery entry whose reply emitted only a resume script; `{outcome, run_id, counts, last_error}`."""
    from coordinator_core.ask_spool import drain, record
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    _seed_repo(root)
    (root / RUN_DIR_ROOT / PREDECESSOR).mkdir(parents=True, exist_ok=True)
    script = str(root / RUN_DIR_ROOT / PREDECESSOR / "resume-script.workflow.mjs").replace("/", "\\")
    sid = _spool(root, "tuRecovery", {"sizing": SIZING, "resume_run_id": PREDECESSOR}, {"recovery_event": {}})

    def evaluate(payload: Any) -> dict:
        return {"hookSpecificOutput": {
            "permissionDecision": "allow", "updatedInput": {"scriptPath": script},
            "permissionDecisionReason": RESUME_REASON,
        }}

    def no_witness_gate(*args: Any, **kwargs: Any) -> None:
        return None

    saved_gate = drain._recovery_gate
    setattr(drain, "_recovery_gate", no_witness_gate)
    try:
        counts = drain.run(str(root), evaluate=evaluate)
    finally:
        setattr(drain, "_recovery_gate", saved_gate)
    minted_path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    pending_path = record.entry_path(str(root), sid)
    path = minted_path if os.path.exists(minted_path) else pending_path
    header = record.read_entry(path)[0] if os.path.exists(path) else {}
    last_error = str(header.get("last_error") or "")
    run_id = header.get("run_id")
    named_no_run = "named no run" in last_error
    outcome = "minted" if run_id == PREDECESSOR else ("refused_named_no_run" if named_no_run else "none")
    return {"outcome": outcome, "run_id": run_id, "counts": counts, "last_error": last_error}


def replay_named_no_run_cap(root: Path) -> dict:
    """Drain a no-run reply `NAMED_NO_RUN_CAP` times; `{outcome, attempts, withdrawn_notice}`."""
    from coordinator_core.ask_spool import drain, record

    _seed_repo(root)
    sid = _spool(root, "tuNoRun", {"sizing": SIZING})

    def evaluate(payload: Any) -> dict:
        return {"hookSpecificOutput": {
            "permissionDecision": "allow", "updatedInput": {"scriptPath": "x"}, "permissionDecisionReason": "Submitted.",
        }}

    notices, capture = _capture_notices()
    saved = drain._notify
    drain._notify = capture
    withdrawn_at = None
    try:
        for attempt in range(1, drain.NAMED_NO_RUN_CAP + 1):
            drain.run(str(root), evaluate=evaluate, now=SETTLED_S * attempt)
            if os.path.exists(record.entry_path(str(root), sid, record.WITHDRAWN_SUFFIX)):
                withdrawn_at = attempt
                break
    finally:
        drain._notify = saved
    final = [n for n in notices if n.get("status") == "withdrawn"]
    return {
        "outcome": "withdrawn" if withdrawn_at else "unbounded", "attempts": withdrawn_at or drain.NAMED_NO_RUN_CAP,
        "cap": drain.NAMED_NO_RUN_CAP, "notice": final[0] if final else None,
    }


def main() -> int:
    os.environ["COORDINATOR_SETTINGS_HOME"] = tempfile.mkdtemp(prefix="recovery-resume-settings-")
    with tempfile.TemporaryDirectory(prefix="recovery-resume-") as tmp:
        resume = replay_resume_script(Path(tmp) / "resume")
        cap = replay_named_no_run_cap(Path(tmp) / "cap")
    if resume["outcome"] == "minted":
        print(f"recovery_resume_script: minted {resume['run_id'] or PREDECESSOR}")
    else:
        print(f"recovery_resume_script: {resume['outcome']}")
    notice = cap["notice"]
    if cap["outcome"] == "withdrawn" and notice:
        print(f"named_no_run_cap: withdrawn after {cap['attempts']} (cap {cap['cap']}); "
              f"run={notice.get('run_id')} remedy={notice.get('remedy')}")
    else:
        print("named_no_run_cap: unbounded")
    ok = (
        resume["outcome"] == "minted" and cap["outcome"] == "withdrawn" and cap["attempts"] == cap["cap"]
        and bool(notice) and bool(notice.get("run_id")) and "engine-ask" in str(notice.get("remedy"))
        and "{sizing: " in str(notice.get("remedy"))
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
