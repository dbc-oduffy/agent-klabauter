"""
coordinator_core.ops.group_em_slot_grant -- JSON-RPC "groupem.slot_grant" and "groupem.slot_check".

Purpose: the box Group EM issues or revokes a memory-slot grant for a run's over-threshold step
("groupem.slot_grant"); a run reads whether its grant exists ("groupem.slot_check"). Both wrap
`group_em.slot_grant`.

Registered in `coordinator_core/ops/__init__.py`'s registration list, `_registry_map.py`'s
`OP_MODULE_MAP`, `op_scopes.py` (scope "none") and `authz/classification.py` (slot_grant MUTATING,
slot_check MUTATING: it appends END for a dead prior run). Both enrolled in `_BUDGETED_ENTRYPOINTS` of the
spawn audit with an empty reachable spawn set.

Negative-spec:
    - Never raises: an invalid param or I/O failure is `{"error": ...}`.
    - Spawns nothing; slot_check reads the grant and its receipt and never waits (the wait is
      client-side). The grant record carries `slot_id`; slot_check returns it in `record`, and a
      slot_check records the grantee's receipt only for the grantee or a wrapper session admitted under the run's grant.
    - Issue is refused unless the calling session is the live verified box holder.
    - A vacant seat is never a refusal for independent work: slot_check admits it on measured
      capacity under FIFO, basis "vacant_seat", with an unsigned capacity record (a non-fit or queued
      run is a wait with a reason); a live holder's missing grant still reads ``admitted`` False.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.group_em import box_registry, prior_teardown, slot_grant
from coordinator_core.ipc import register_op


def _fit_refusal(grantee: str, run: str, declared_peak_mb: object) -> Optional[dict]:
    """The issuance memory-fit check: None when the grant fits (or its other fields are invalid, which
    ``issue_slot_grant`` refuses itself), else the refusal reply; writes nothing.

    Runs ``box_memory_host.grant_fit``, the arithmetic the kernel own-grant admit uses, so a granted
    slot is never held by the kernel for the same budget. A lookup that raises is reported, never raised.
    """
    peak = slot_grant.valid_peak_mb(declared_peak_mb)
    if peak is None:
        return None
    try:
        import dataclasses

        from coordinator_core.bash_guards import _heavy_command_class as hcc

        grantee_sid, _row = slot_grant._resolve_grantee(grantee)
        if not slot_grant._safe_sid(grantee_sid):
            return None
        host = hcc._load_box_memory_host()
        status = host.read_memory_status()
        fit_report: dict = {}
        verdict = host.grant_fit(
            host.admission_file(), peak, status, session_id=grantee_sid, run=run, report=fit_report,
            commit_limit=status.commit_limit,
        )
        if verdict.admit:
            return None
        return {
            "ok": False, "reason": "does-not-fit",
            "fit": {**dataclasses.asdict(verdict), "hold_reason": verdict.hold_reason,
                    "reserved_mb": fit_report.get("reserved", 0) / 1024**2, "peak_mb": peak},
        }
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise
        return {"error": f"fit check failed: {type(exc).__name__}: {exc}"}


def _vram_refusal(declared_vram_mb: object) -> Optional[dict]:
    """The issuance VRAM-fit check: None when no valid VRAM is declared, the local box sample has no GPU
    row with measured VRAM, or the figure fits the freest GPU's free VRAM (``capacity_admit.headroom``);
    else the refusal reply. Writes nothing; a failing sample is reported, never raised."""
    vram = slot_grant.valid_vram_mb(declared_vram_mb)
    if vram is None:
        return None
    try:
        from coordinator_core.group_em import capacity_admit, capacity_probe

        free = capacity_admit.headroom(capacity_probe.sample())
        avail = free["vram_mib"]
        if avail is None or vram <= avail:
            return None
        return {
            "ok": False, "reason": "does-not-fit",
            "fit": {"axis": "vram_mib", "vram_mb": vram, "free_vram_mib": avail, "gpu_index": free["gpu_index"]},
        }
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise
        return {"error": f"vram fit check failed: {type(exc).__name__}: {exc}"}


def _peak_rises(grantee: str, run: str, declared_peak_mb: object, field: str = "declared_peak_mb") -> bool:
    """True when an amend declares a valid ``field`` figure (peak, or ``declared_vram_mb``) above the existing
    grant's (or no existing grant is readable, so the fit check stays the safe default); False when none is
    declared or it does not rise."""
    new = slot_grant.valid_peak_mb(declared_peak_mb)
    if new is None:
        return False
    try:
        grantee_sid, _row = slot_grant._resolve_grantee(grantee)
        _granted, record = slot_grant.check_slot_grant(grantee_sid or grantee, run)
        old = slot_grant.valid_peak_mb((record or {}).get(field))
    except Exception:  # noqa: BLE001 -- degrade to the fit check
        return True
    return old is None or new > old


#: Every param key the op reads; any other key is reported under ``ignored`` in the reply.
_ACCEPTED_KEYS = frozenset({
    "action", "grantee", "run", "declared_peak_mb", "declared_vram_mb", "note", "ttl_minutes", "run_prefix",
    "run_set", "test_slot", "headless", "render_reason", "box_id",
})


@register_op("groupem.slot_grant")
def _groupem_slot_grant(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.slot_grant" handler.

    Params:
        action (str, optional) -- "issue" (default), "revoke" or "amend". Amend changes only the
            named fields of the existing grant in place (same slot_id, issued_at and receipt; no
            grant is ``ok`` False reason "absent"); the memory-fit check runs only when
            declared_peak_mb rises above the grant's.
        grantee (str) -- grantee session id, or a registry name resolving to one session.
        run (str) -- run label the grant names.
        declared_peak_mb (number) -- required for issue; optional for amend.
        note (str) -- required for issue; optional for amend.
        ttl_minutes (int, optional) -- issue or amend; defaults to the module default on issue, and on
            amend re-expires the grant that long after its original issued_at.
        run_prefix (str, optional) -- issue or amend; also admits a launch key run starting with it.
        run_set (list of str, optional) -- issue or amend; also admits a launch key run in the set.
        test_slot (bool, optional) -- issue only; default false leaves non-test slots unchanged.
        headless (bool, optional) -- issue only; True declares a headless test slot.
        render_reason (str, optional) -- issue only; required when test_slot is true and headless is not True.
        box_id (str, optional) -- issue only; a registered box other than this one. The grant is admitted
            against that box's registered specs (the local memory-fit and VRAM-fit checks are skipped) and an
            unknown id replies ``UNKNOWN_BOX: <box_id>``. A non-str value is an {"error"}.
        declared_vram_mb (number, optional) -- issue or amend; a positive VRAM figure stored on the grant
            record (``VRAM_INVALID`` otherwise). When the local box sample has GPU rows it must fit the
            freest GPU's free VRAM (``does-not-fit`` otherwise; amend checks only a rising figure); with no
            GPU rows the check is skipped. Amend changes it in place.

    Returns:
        {"ok": True, "reason", "record"} or {"ok": False, "reason"} on refusal,
        or {"error": str} on an invalid param. Any param key the op does not read is never refused: it is
        listed in the reply as ``"ignored": [keys]`` (sorted), whatever the outcome.
    """
    p = params if isinstance(params, dict) else {}
    reply = _slot_grant_reply(p)
    ignored = sorted(str(k) for k in p if k not in _ACCEPTED_KEYS)
    if ignored:
        reply["ignored"] = ignored
    return reply


def _slot_grant_reply(p: dict) -> dict:
    """The grant op's reply for ``p`` before the ``ignored`` list is attached."""
    action = p.get("action", "issue")
    grantee, run = p.get("grantee"), p.get("run")
    if action not in ("issue", "revoke", "amend"):
        return {"error": "action must be 'issue', 'revoke' or 'amend'"}
    if not isinstance(grantee, str) or not grantee or not isinstance(run, str) or not run:
        return {"error": "grantee and run (non-empty str) are required"}
    try:
        if action == "revoke":
            res = slot_grant.revoke_slot_grant(grantee, run)
        else:
            kwargs = {}
            if "ttl_minutes" in p:
                kwargs["ttl_minutes"] = p["ttl_minutes"]
            for key in ("run_prefix", "run_set"):
                if key in p:
                    kwargs[key] = p[key]
            if action == "issue":
                for key in ("test_slot", "headless", "render_reason"):
                    if key in p:
                        kwargs[key] = p[key]
            box_id = p.get("box_id")
            if box_id is not None:
                if not isinstance(box_id, str) or not box_id:
                    return {"error": "box_id must be a non-empty str when given"}
                kwargs["box_id"] = box_id
            remote = box_id is not None and not box_registry.same_box(box_id, box_registry.local_box_id())
            if action == "amend":
                if "note" in p:
                    kwargs["note"] = p["note"]
                if "declared_peak_mb" in p:
                    kwargs["declared_peak_mb"] = p["declared_peak_mb"]
                if "declared_vram_mb" in p:
                    kwargs["declared_vram_mb"] = p["declared_vram_mb"]
                refusal = None if remote or not _peak_rises(grantee, run, p.get("declared_peak_mb")) else _fit_refusal(
                    grantee, run, p.get("declared_peak_mb")
                )
                if refusal is None and not remote and _peak_rises(
                    grantee, run, p.get("declared_vram_mb"), "declared_vram_mb"
                ):
                    refusal = _vram_refusal(p.get("declared_vram_mb"))
                if refusal is not None:
                    return refusal
                res = slot_grant.amend_slot_grant(grantee, run, **kwargs)
            else:
                refusal = None if remote else _fit_refusal(grantee, run, p.get("declared_peak_mb"))
                if refusal is None and not remote:
                    refusal = _vram_refusal(p.get("declared_vram_mb"))
                if refusal is not None:
                    return refusal
                if "declared_vram_mb" in p:
                    kwargs["declared_vram_mb"] = p["declared_vram_mb"]
                res = slot_grant.issue_slot_grant(
                    grantee, run, p.get("declared_peak_mb"), p.get("note", ""), **kwargs
                )
        return {"ok": res.ok, "reason": res.reason, "record": res.record}
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise
        return {"error": f"{type(exc).__name__}: {exc}"}


@register_op("groupem.slot_check")
def _groupem_slot_check(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.slot_check" handler.

    Params:
        session_id (str) -- the run's session id.
        run (str) -- run label.
        repo (str, optional) -- repo name whose earlier runs are reconciled; default the caller
            session's registry cwd repo root name.

    Returns:
        {"granted": bool, "record": dict | None, "admitted": bool, "basis": str, "prior_teardown": list}
        or {"error": str}. ``prior_teardown`` holds one ``{run, reconciled, reason}`` per earlier run of
        the repo with a START and no END; one whose pids are all dead has its END appended
        (``reconciled`` True), the rest stay flagged False. It never changes ``admitted``.
        ``granted`` is a live holder's grant for the run, as before. ``admitted`` is True also on a
        vacant seat (``basis`` "vacant_seat": no live Group EM, measured headroom governs, no grant);
        ``record`` is then the unsigned capacity admission (measured headroom, FIFO position), or on a
        wait (``admitted`` False) a wait record whose ``reason`` names capacity or queue position.
    """
    p = params if isinstance(params, dict) else {}
    sid, run = p.get("session_id"), p.get("run")
    if not isinstance(sid, str) or not sid or not isinstance(run, str) or not run:
        return {"error": "session_id and run (non-empty str) are required"}
    prior = prior_teardown.reconcile_prior_teardowns(prior_teardown.resolve_repo(sid, p.get("repo")), run)
    granted, record = slot_grant.check_slot_grant(sid, run)
    if granted:
        return {"granted": True, "record": record, "admitted": True, "basis": "grant", "prior_teardown": prior}
    admitted, basis, admission = slot_grant.check_admission(sid, run)
    if basis == slot_grant.VACANT_SEAT:
        reply = {"granted": False, "record": admission, "admitted": admitted, "basis": basis}
        if not admitted and admission:
            reply["reason"] = admission.get("reason")
        reply["prior_teardown"] = prior
        return reply
    return {"granted": False, "record": record, "admitted": admitted, "basis": basis, "prior_teardown": prior}
