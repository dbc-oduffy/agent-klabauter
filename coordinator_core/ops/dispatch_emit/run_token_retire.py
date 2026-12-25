"""Retire a run's held token record when its holder is a terminal fire of the caller's own session, or when
`args.takeover` / `args.fresh` names a holder that is not live, so the re-mint `run_token.mint` guards with
`RunInFlight` can proceed.

Invariant: a holder of another session that `resume_gate.driver_verdict` reports live is never retired, with
or without a takeover reason or `fresh`. Fails closed (returns False) on any read error or when
`run_token._write_retired` no longer has the `(repo_root, run_id, record, cause)` shape.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ops.dispatch_emit import resume_gate, run_token

BASIS_OWN_TERMINAL_FIRE = "own-session-terminal-fire"
BASIS_TAKEOVER = "takeover-holder-not-live"
BASIS_FRESH = "fresh-holder-not-live"
_WRITE_RETIRED_PARAMS = ("repo_root", "run_id", "record", "cause")


def _write_retired_shape_ok() -> bool:
    try:
        return tuple(inspect.signature(run_token._write_retired).parameters) == _WRITE_RETIRED_PARAMS
    except (AttributeError, TypeError, ValueError):
        return False


def _log_takeover(root: Path, run_id: str, holder: str, caller: str, reason: str) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rd = record_dir(root, run_id)
        rd.mkdir(parents=True, exist_ok=True)
        resume_gate.record_takeover(rd, holder, caller, reason)
    except OSError:
        pass


def retire_terminal_holder(
    root: Path, run_id: str, *, caller_session: Optional[str], takeover_reason: Optional[str], fresh: bool
) -> bool:
    """True when `run_id`'s held record was retired so the caller may re-mint; False leaves it untouched.

    Retires when (a) the holder is `caller_session` and the run's newest fire is terminal, or (b) the caller
    passed `takeover_reason` or `fresh`, the holder is another session, and `driver_verdict` does not report
    it live. A (b) takeover reason is logged through `resume_gate.record_takeover`."""
    try:
        root = Path(root)
        if not _write_retired_shape_ok():
            return False
        record = run_token._read_rec(root, run_id)
        if not isinstance(record, dict) or record.get("run_id") != run_id or run_token.is_unreadable(record):
            return False
        holder = record.get("session_id")
        if not isinstance(holder, str) or not holder:
            return False
        reason = takeover_reason.strip() if isinstance(takeover_reason, str) else ""
        basis: Optional[str] = None
        if caller_session and holder == caller_session:
            if resume_gate._terminal_fire_evidence(root, run_id) is not None:
                basis = BASIS_OWN_TERMINAL_FIRE
        elif reason or fresh:
            if not resume_gate.driver_verdict(root, holder, run_id).get("live"):
                basis = BASIS_TAKEOVER if reason else BASIS_FRESH
        if basis is None:
            return False
        cause: dict[str, Any] = {"path": f"{__name__}:retire_terminal_holder", "basis": basis}
        run_token._write_retired(root, run_id, record, cause)
        run_token._unlink_both(root, run_id)
        if basis == BASIS_TAKEOVER and caller_session:
            _log_takeover(root, run_id, holder, caller_session, reason)
        return True
    except Exception:  # noqa: BLE001 -- a retire that cannot be proven leaves the refusal standing
        return False


def mint_retiring_terminal_holder(
    root: Path, run_id: str, script_path: str, *, caller_session: Optional[str], params: Any, **mint_kwargs: Any
) -> str:
    """`run_token.mint`; on `RunInFlight`, one `retire_terminal_holder` and one retry. A False retire, or a
    second `RunInFlight`, raises as `mint` does. A string `params["launcher_id"]` (the launcher's run-parent id
    its child emit carries) is passed to `mint` unless the caller named one."""
    launcher_id = params.get("launcher_id") if isinstance(params, dict) else None
    if isinstance(launcher_id, str) and launcher_id:
        mint_kwargs.setdefault("launcher_id", launcher_id)
    try:
        return run_token.mint(root, run_id, script_path, **mint_kwargs)
    except run_token.RunInFlight:
        if not retire_terminal_holder(
            root, run_id, caller_session=caller_session,
            takeover_reason=resume_gate.takeover_reason(params),
            fresh=isinstance(params, dict) and params.get("fresh") is True,
        ):
            raise
    return run_token.mint(root, run_id, script_path, **mint_kwargs)
