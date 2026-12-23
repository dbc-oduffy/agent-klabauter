"""`dispatch.live_measure`: the engine-owned restart-and-measure leg of a run, with its G-EM slot request.

Two op verbs, neither blocking (no sleep): `slot-post` posts one REQUEST line when a G-EM is live,
`slot-poll` reads the grant once. The stage's own timer lives in `wait_for_slot`, run by the spawned
`run` leg (`python -m coordinator_core.ops.dispatch_emit.live_measure_stage run ...`), outside any op budget.
After the grant the leg restarts the serve rooted at the run's own tree and runs the measure command there.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit.halt_remedy_class import remedy_or_halt
from coordinator_core.ops.dispatch_emit.live_leg import LiveLeg, classify_live_leg

OP_NAME = "dispatch.live_measure"
VERB_SLOT_POST = "slot-post"
VERB_SLOT_POLL = "slot-poll"
HALT_LIVE_LEG_SLOT_WAIT = "live-leg-slot-wait"
STATUS_MET = "met"
STATUS_NOT_MET = "not_met"
STATUS_SLOT_WAIT = "slot_wait"
STATUS_ERROR = "error"
EVIDENCE_PREFIX = "live-measure:"
SLOT_WAIT_TIMEOUT_S = 900.0
SLOT_POLL_S = 5.0
STEP_TIMEOUT_S = 1800.0
_TAIL_CHARS = 600


def worst_case_leg_s() -> float:
    """The most one `run` leg can take: one slot wait, then one restart and one measure step.

    The agent leg runs backgrounded with no Bash timeout, so this sum is the stage's only bound.
    """
    return SLOT_WAIT_TIMEOUT_S + 2 * STEP_TIMEOUT_S
_AGENT_KLABAUTER_MARKER = ("coordinator_core", "warm", "pair_stop.py")


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _slot_threshold_mb() -> int:
    from coordinator_core.group_em.slot_wait import SLOT_THRESHOLD_MB

    return SLOT_THRESHOLD_MB


def slot_peak_mb(leg: LiveLeg) -> int:
    """The peak the REQUEST declares: the row's own, else one MB over the slot threshold so a live G-EM always sees it."""
    return leg.peak_mb if leg.peak_mb is not None else _slot_threshold_mb() + 1


def load_leg(plan_path: str, row_id: str, repo_root: Path) -> Optional[LiveLeg]:
    """Classify plan row `row_id` through `live_leg.classify_live_leg`; None when the plan, the row or the shape is absent."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus
    from coordinator_core.ops.plan_tasks_render import load_rows

    path = Path(plan_path)
    path = path if path.is_absolute() else Path(repo_root) / path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    loaded = load_rows(text)
    if loaded.status is not LocateStatus.LOCATED:
        return None
    for row in loaded.rows:
        if str(row.get("id")) == row_id:
            return classify_live_leg(row)
    return None


def leg_test_scope(measure_command: str) -> list[str]:
    """The pytest positionals of `measure_command`, parsed by the suite guard's own parser; [] when it is not a pytest invocation."""
    from coordinator_core.bash_guards.check_test_suite_invocation import _command_pytest_positionals

    try:
        argv = shlex.split(measure_command, posix=os.name != "nt")
    except ValueError:
        return []
    return _command_pytest_positionals([argv])


def slot_post(
    leg: LiveLeg,
    session_id: str,
    run_id: str,
    *,
    directory: Optional[Path] = None,
    box_holder: Optional[Callable[[], Optional[dict]]] = None,
    post: Optional[Callable[..., dict]] = None,
) -> dict:
    """Post one REQUEST for `leg`'s peak when a G-EM is live; never sleeps.

    Reply: `admitted` (no grant is owed: under threshold or no live G-EM), `posted`, `reason`, `peak_mb`;
    a posted reply also carries `test_scope` (the leg's pytest targets, [] when its measure command is no pytest run).
    A refused post is `admitted` False with the post's reason.
    """
    from coordinator_core.group_em import admission_post, nomination
    from coordinator_core.group_em.suite_grant import _safe_sid

    peak = slot_peak_mb(leg)
    if peak <= _slot_threshold_mb():
        return {"admitted": True, "posted": False, "reason": "under_threshold", "peak_mb": peak}
    holder = box_holder() if box_holder is not None else nomination.box_holder(directory)
    if holder is None or not holder.get("live"):
        return {"admitted": True, "posted": False, "skipped": True, "reason": "no_g_em", "peak_mb": peak}
    if not (_safe_sid(session_id) and _safe_sid(run_id)):
        return {"admitted": False, "posted": False, "reason": "bad_run", "peak_mb": peak}
    poster = post if post is not None else admission_post.post
    posted = poster("REQUEST", session_id, run=run_id, directory=directory, declared_peak_mb=peak)
    if not posted.get("posted"):
        return {"admitted": False, "posted": False, "reason": f"post_failed:{posted.get('reason') or 'unknown'}", "peak_mb": peak}
    return {
        "admitted": False, "posted": True, "reason": "requested", "peak_mb": peak,
        "test_scope": leg_test_scope(leg.measure_command),
    }


def slot_poll(
    session_id: str,
    run_id: str,
    peak_mb: float,
    scope: Sequence[str] = (),
    *,
    directory: Optional[Path] = None,
    check: Optional[Callable[..., tuple]] = None,
    carry: Optional[Callable[..., dict]] = None,
) -> dict:
    """One `slot_grant.check_slot_grant` read: `{granted, peak_mb}`; never sleeps.

    On a granted read the reply adds `test_grant`: the `carry_measured_test_grant` result for `scope`
    (the leg's pytest targets), or `{granted: False, reason: "no-test-targets"}` for an empty scope, which
    mints nothing; an ungranted read mints nothing and adds no key.
    """
    from coordinator_core.group_em import slot_grant

    reader = check if check is not None else slot_grant.check_slot_grant
    granted, _record = reader(session_id, run_id, directory, peak_mb=peak_mb)
    reply: dict = {"granted": bool(granted), "peak_mb": peak_mb}
    if not granted:
        return reply
    if not scope:
        reply["test_grant"] = {"granted": False, "reason": "no-test-targets"}
        return reply
    if carry is None:
        from coordinator_core.session.measured_test_grant import carry_measured_test_grant as carry
    reply["test_grant"] = carry(
        list(scope), f"measured test leg of run {run_id}: G-EM slot GO", session_id=session_id
    )
    return reply


def _release_test_grant(session_id: str) -> bool:
    """Hand back a grant this stage minted and its scope sidecar (a PM or other ceremony grant stays); False when nothing was released or the module cannot."""
    try:
        from coordinator_core.session.grant_scope import revoke_tier_u_grant_scope
        from coordinator_core.session.measured_test_grant import release_measured_test_grant

        released = bool(release_measured_test_grant(session_id=session_id))
        if released:
            revoke_tier_u_grant_scope(session_id=session_id)
        return released
    except Exception:  # noqa: BLE001 - a release failure never masks the leg's own result
        return False


class SlotNotGranted(RuntimeError):
    """One wait attempt ended without a grant."""


def wait_for_slot(
    leg: LiveLeg,
    session_id: str,
    run_id: str,
    *,
    timeout_s: float = SLOT_WAIT_TIMEOUT_S,
    poll_s: float = SLOT_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    post: Callable[[LiveLeg, str, str], dict] = slot_post,
    poll: Callable[[str, str, float, Sequence[str]], dict] = slot_poll,
) -> Optional[dict]:
    """Post and poll for the slot with this stage's own timer; None once admitted, else the `live-leg-slot-wait` halt.

    The attempt posts the REQUEST and polls until `timeout_s`; with no grant the halt returns through
    `remedy_or_halt` as the held notice, with `next_action` a refire after the grant.
    """

    def attempt(_n: int) -> None:
        posted = post(leg, session_id, run_id)
        if posted.get("admitted"):
            return None
        if not posted.get("posted"):
            raise SlotNotGranted(str(posted.get("reason") or "post refused"))
        peak = posted["peak_mb"]
        scope = posted.get("test_scope") or ()
        deadline = clock() + max(0.0, float(timeout_s))
        while True:
            if poll(session_id, run_id, peak, scope).get("granted"):
                return None
            if clock() >= deadline:
                raise SlotNotGranted(f"no G-EM slot grant within {timeout_s:g}s")
            sleep(max(0.0, float(poll_s)))

    def halt(failures: Sequence[str]) -> dict:
        return {
            "status": STATUS_SLOT_WAIT,
            "halted": HALT_LIVE_LEG_SLOT_WAIT,
            "detail": "; ".join(failures),
            "next_action": "refire-after-slot-grant",
        }

    return remedy_or_halt(HALT_LIVE_LEG_SLOT_WAIT, attempt, halt)


def is_agent_klabauter_root(tree: Path) -> bool:
    """True when `tree` carries the engine's own warm-pair module (its serve restarts through `pair_stop`)."""
    return Path(tree, *_AGENT_KLABAUTER_MARKER).is_file()


def _tail(text: str) -> str:
    return text.strip()[-_TAIL_CHARS:]


def _argv(command: str) -> list[str]:
    """`command` as an argv (no shell); a bare `python` is this interpreter, which carries `coordinator_core`."""
    parts = shlex.split(command, posix=os.name != "nt")
    if os.name == "nt":
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]
    if parts and parts[0] in ("python", "python3"):
        parts[0] = sys.executable
    return parts


def _run_argv(argv: list[str], cwd: Path, timeout_s: float) -> tuple[int, str]:
    if not argv or not (shutil.which(argv[0]) or Path(argv[0]).is_file()):
        return 127, f"not an executable command: {argv[:1]}"
    try:
        done = subprocess.run(
            argv, cwd=str(cwd), shell=False, capture_output=True, text=True, errors="replace",
            timeout=timeout_s, creationflags=_no_window(),
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s:g}s"
    except OSError as exc:
        return 126, f"{type(exc).__name__}: {exc}"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _restart(
    leg: LiveLeg, tree: Path, timeout_s: float, restart_pair: Optional[Callable[[Path], Any]]
) -> Optional[str]:
    """None when the serve restarted, else why not. A agent-klabauter root restarts through `pair_stop.restart_warm_pair`."""
    if is_agent_klabauter_root(tree):
        if restart_pair is None:
            from coordinator_core.warm.pair_stop import restart_warm_pair as restart_pair
        result = restart_pair(tree)
        return None if result.ok() else f"restart {result.outcome}"
    if not leg.restart_command:
        return "restart command is prose only: no backticked span to run"
    try:
        argv = _argv(leg.restart_command)
    except ValueError as exc:
        return f"restart command unparseable: {exc}"
    code, out = _run_argv(argv, tree, timeout_s)
    return None if code == 0 else f"restart exit {code}: {_tail(out)}"


def _scratch_log(tree: Path, run_id: str, row_id: str, text: str, scratch_dir: Optional[Path]) -> None:
    try:
        if scratch_dir is None:
            from coordinator_core import temp_layout

            scratch_dir = temp_layout.scratch_root(tree)
        log = Path(scratch_dir) / "live-measure" / run_id / f"{row_id}.log"
        from coordinator_core import run_scratch

        run_scratch.ensure_root_entry(log.parent, "ops.dispatch_emit.live_measure_stage")
        log.write_text(text, encoding="utf-8")
    except OSError:
        return


def _record(plan_path: str, row_id: str, text: str, tree: Path) -> Optional[str]:
    """Append `text` as evidence on plan row `row_id` through `plan.tasks.mutate` evidence-append, marked `met`
    by its own status word so a failed measure never closes the row; None, else the refusal."""
    from coordinator_core.ops import plan_tasks_mutate

    reply = asyncio.run(
        plan_tasks_mutate._handler(
            {
                "verb": "evidence-append", "plan_path": plan_path, "id": row_id, "text": text,
                "met": not text.startswith(f"{EVIDENCE_PREFIX} {STATUS_NOT_MET}"),
            },
            tree,
        )
    )
    return None if reply.get("exit_code") == 0 else str(reply.get("error") or reply)[:300]


def run_leg(
    leg: LiveLeg,
    plan_path: str,
    run_id: str,
    tree: Path,
    *,
    step_timeout_s: float = STEP_TIMEOUT_S,
    restart_pair: Optional[Callable[[Path], Any]] = None,
    record: Callable[[str, str, str, Path], Optional[str]] = _record,
    scratch_dir: Optional[Path] = None,
) -> dict:
    """Restart the serve rooted at `tree`, run the measure command there, record the evidence.

    Met iff the measure command exits 0. A failed restart or a non-zero measure records
    `live-measure: not_met <tail>`: a genuine failure of the row, never an EM-owned leg.
    """
    tree = Path(tree)
    why = _restart(leg, tree, step_timeout_s, restart_pair)
    if why is None:
        try:
            code, out = _run_argv(_argv(leg.measure_command), tree, step_timeout_s)
        except ValueError as exc:
            code, out = 2, f"measure command unparseable: {exc}"
        _scratch_log(tree, run_id, leg.row_id, out, scratch_dir)
        status = STATUS_MET if code == 0 else STATUS_NOT_MET
        detail = _tail(out) if code == 0 else f"exit {code}: {_tail(out)}"
        if is_agent_klabauter_root(tree):
            detail = f"restarted via warm pair (the row's restart command is not run); {detail}"
    else:
        status, detail = STATUS_NOT_MET, why
    refused = record(plan_path, leg.row_id, f"{EVIDENCE_PREFIX} {status} {detail}".strip(), tree)
    if refused:
        return {"status": STATUS_ERROR, "detail": f"evidence not recorded: {refused}", "row": leg.row_id}
    return {"status": status, "detail": detail, "row": leg.row_id}


def run_stage(
    plan_path: str,
    row_id: str,
    run_id: str,
    session_id: str,
    tree: Path,
    *,
    wait: Callable[..., Optional[dict]] = wait_for_slot,
    run: Callable[..., dict] = run_leg,
    release: Callable[[str], Any] = _release_test_grant,
    **wait_kw: Any,
) -> dict:
    """The stage for one row: classify, take the G-EM slot, run the leg. Reply carries `status` (met|not_met|slot_wait|error).

    The measured test grant the slot GO minted is released when the stage ends, whatever its outcome.
    """
    leg = load_leg(plan_path, row_id, tree)
    if leg is None:
        return {"status": STATUS_ERROR, "detail": f"row {row_id!r} is not a live-measure leg in {plan_path}", "row": row_id}
    try:
        halt = wait(leg, session_id, run_id, **wait_kw)
        if halt is not None:
            return {**halt, "row": row_id}
        return run(leg, plan_path, run_id, tree)
    finally:
        release(session_id)


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """`dispatch.live_measure`: one non-blocking slot step for a live-measure row.

    Params: ``verb`` (`slot-post` | `slot-poll`), ``session_id``, ``run_id``; `slot-post` also ``plan_path``
    and ``row_id``, `slot-poll` also ``peak_mb`` and optional ``scope`` (the `slot-post` reply's `peak_mb` and `test_scope`). Replies: see `slot_post`, `slot_poll`.
    """
    verb = str(params.get("verb") or "")
    session_id, run_id = str(params.get("session_id") or ""), str(params.get("run_id") or "")
    if verb == VERB_SLOT_POST:
        root = Path(repo_root) if repo_root is not None else Path.cwd()
        leg = load_leg(str(params.get("plan_path") or ""), str(params.get("row_id") or ""), root)
        if leg is None:
            return {"error": "row is not a live-measure leg", "exit_code": 1}
        return slot_post(leg, session_id, run_id)
    if verb == VERB_SLOT_POLL:
        peak = params.get("peak_mb")
        if isinstance(peak, bool) or not isinstance(peak, (int, float)):
            return {"error": "peak_mb is required", "exit_code": 1}
        scope = params.get("scope") or []
        if not isinstance(scope, list) or not all(isinstance(p, str) for p in scope):
            return {"error": "scope must be a list of strings", "exit_code": 1}
        return slot_poll(session_id, run_id, float(peak), scope)
    return {"error": f"unknown verb {verb!r}: {VERB_SLOT_POST} | {VERB_SLOT_POLL}", "exit_code": 1}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """`run` leg entry: prints the stage reply as the last stdout line; exit 0 met, 1 not_met, 2 slot_wait or error."""
    parser = argparse.ArgumentParser(prog="live_measure_stage")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--plan", required=True)
    run.add_argument("--row", required=True)
    run.add_argument("--run-id", required=True)
    run.add_argument("--session-id", default="")
    run.add_argument("--repo-root", required=True)
    run.add_argument("--timeout-s", type=float, default=SLOT_WAIT_TIMEOUT_S)
    args = parser.parse_args(argv)
    session_id = args.session_id
    if not session_id:
        from coordinator_core.session import core

        session_id = core.resolve_session_id() or ""
    reply = run_stage(
        args.plan, args.row, args.run_id, session_id, Path(args.repo_root), timeout_s=args.timeout_s
    )
    print(json.dumps(reply, separators=(",", ":")))
    return {STATUS_MET: 0, STATUS_NOT_MET: 1}.get(reply.get("status"), 2)


if __name__ == "__main__":
    sys.exit(main())
