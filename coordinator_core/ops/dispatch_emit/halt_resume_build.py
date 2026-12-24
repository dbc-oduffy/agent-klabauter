"""Halt-time producer of the halt-resume record: runs once, detached, off the halting op's path.

`build(root, run_id)` runs what the inline resume path ran (the sizing gate, `sizing_fire.resumable_plan`,
`ask_compose.compose_ask_script`, `emit.resume_landed_state`) and writes `resume.json` beside
`halted.json` with the fingerprint of its inputs. It also serves as the background recompose a
fingerprint mismatch spawns. `write_halt_marker` schedules it through `ops.ceremony.detached_spawn`,
which runs a script by absolute path, so this file carries a `__main__` taking root and run_id.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import os
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import PackReadDeadline, retry_past_stall
from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_SOURCE_PM, HALT_PLAN_FIELD, record_dir
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import PROMPTS_DIR, deliver_script
from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE

COMPOSED_SCRIPT_FILE = RESUME_SCRIPT_FILE
REFUSAL_BACKOFF_S = 300

# recompose_script's reason prefix for a persisting storage stall: retryable, never a refusal.
STALL_REASON_PREFIX = "pack-read-stall:"

_BUILDING: contextvars.ContextVar[frozenset] = contextvars.ContextVar("halt_resume_building", default=frozenset())


def _build_key(root, run_id: str) -> tuple[str, str]:
    return os.path.normcase(os.path.abspath(root)), run_id


def building(root, run_id: str) -> bool:
    """True inside this context's own `build` of the run: its compose-time gate stages the run's manifest before the script exists."""
    return _build_key(root, run_id) in _BUILDING.get()


@contextlib.contextmanager
def _building(root, run_id: str):
    token = _BUILDING.set(_BUILDING.get() | {_build_key(root, run_id)})
    try:
        yield
    finally:
        _BUILDING.reset(token)


def _jsonable(value):
    """JSON-safe copy: dataclasses and named tuples become dicts, sets become sorted lists."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, tuple) and hasattr(value, "_asdict"):
        return _jsonable(value._asdict())
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(v) for v in value), key=str)
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return value.as_posix()
    return value


def _landed_state_sha(root: Path, plan_rel: Optional[str]) -> Optional[str]:
    """Newest checkpoint sha for the plan, else the newest ledger-check halt sha; None when neither."""
    if not plan_rel:
        return None
    from coordinator_core.ops.dispatch_emit.emit import resume_landed_state

    landed = resume_landed_state(root, plan_rel)
    return (landed.checkpoint_shas[0] if landed.checkpoint_shas else None) or landed.ledger_sha


def _stage_identity(root: Path, run_id: str) -> tuple[str, str]:
    """The run stage's ``(fire_id, worker)``, each "" when absent or not a string; worker is the stage `session_id`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    stage = read_run_stage(root, run_id) or {}
    fire, worker = stage.get("fire_id"), stage.get("session_id")
    return (fire if isinstance(fire, str) else "", worker if isinstance(worker, str) else "")


def _read_resume_inputs(root: Path, run_id: str, sizing_rel: str) -> tuple:
    """The resume's read-only inputs as ``(ask_sizing, resume)``: the sizing gate's verdict and `resumable_plan`'s plan (None when none)."""
    from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit
    from coordinator_core.ops.dispatch_emit.sizing_fire import (
        ask_resume_needs_sizing, load_sizing_effective, resolve_arm, resumable_plan,
    )

    def _read_only() -> tuple:
        if ask_resume_needs_sizing(root, sizing_rel, run_id):
            from coordinator_core.ops.dispatch_emit.op import _resolve_plan_blitz_args

            return {"writes": [], "batons": [], "plan_blitz_args": _resolve_plan_blitz_args(None)}, None
        gated = _gate_sizing_at_emit(root, sizing_rel, [])
        effective = load_sizing_effective(root, sizing_rel)
        return gated, resumable_plan(effective, sizing_rel, root, resolve_arm(effective), eviction_run_id=run_id)

    return retry_past_stall(resolve_git_common_dir(root), _read_only)


def _compose_kwargs(
    root: Path, rd: Path, run_id: str, sizing_rel: str, fragments: dict, ask_sizing: dict, resume,
    *, session_id, run_base, stop_after,
) -> dict:
    """The `compose_ask_script` keyword arguments of a halted run's resume script; ``fragments`` is its staged-body sink."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.dispatch_emit.emit import resolve_agent_type_host
    from coordinator_core.ops.dispatch_emit.halt_tree_evict import EVICTED_FILE
    from coordinator_core.ops.dispatch_emit.op import _installed_plugin_root
    from coordinator_core.ops.dispatch_emit.pending_oracle import REVIEW_ONLY_SCOPE, sizing_scope
    from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN

    roster, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    return dict(
        staged_out=fragments,
        review_roster_fragment=roster,
        review_stage_schemas=schemas,
        repo_root=root.as_posix(),
        prompt=None,
        sizing_rel=sizing_rel,
        run_id=run_id,
        session_id=session_id or None,
        script_path=(rd / COMPOSED_SCRIPT_FILE).relative_to(root).as_posix(),
        plan_blitz_args=ask_sizing.get("plan_blitz_args"),
        writes=ask_sizing.get("writes", ()),
        agent_type_host=resolve_agent_type_host(
            coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
            claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT") or _installed_plugin_root(),
        ),
        baton=ask_sizing.get("baton"),
        accept_pending=bool(ask_sizing.get("accept_pending")),
        in_run_commit=True,
        resume_script=True,
        review_only=sizing_scope(root, sizing_rel) == REVIEW_ONLY_SCOPE,
        ask_source=ASK_SOURCE_PM,
        run_base_sha=run_base,
        stop_after=stop_after,
        # A row resume must select missing outputs before stage restores any of them.
        restore_evicted_run=(resume is None or not resume.incomplete)
        and (rd / EVICTED_FILE).is_file(),
    )


def compose_only(root, run_id: str, out_dir) -> dict:
    """Compose a halted run's resume script into ``out_dir`` without touching the run's record dir.

    Writes the delivered script, `prompts/<name>.md` for each staged body, `phases/<name>.phase-<sha>.workflow.mjs`
    for each phase child and `prompts/manifest.json` under ``out_dir`` only; the script's staged pointers still name
    the run's own record-dir path, so its byte count equals the production script's. Returns
    ``{bytes, staged, children, worker_scope}``: the delivered script's UTF-8 size, the staged prompt count, each
    phase child's `{name, bytes, under_cap}`, and the rows/agents the compose selects (`rows` = the resume plan's incomplete rows,
    `kept`, `agents` = the resolved agent-type host). Raises `ValueError` when the run has no halted marker
    naming a sizing; a compose refusal (`_OverCap` included) propagates.
    """
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

    root, out = Path(root), Path(out_dir)
    rd = record_dir(root, run_id)
    marker = halted_run._read(rd)
    if not marker or marker.get("status") != STATUS_HALTED or not marker.get("sizing_rel"):
        raise ValueError(f"run {run_id} has no halted marker naming a sizing")
    sizing_rel = marker["sizing_rel"]
    fragments: dict = {}
    ask_sizing, resume = _read_resume_inputs(root, run_id, sizing_rel)
    kwargs = _compose_kwargs(
        root, rd, run_id, sizing_rel, fragments, ask_sizing, resume,
        session_id=hrr.recorded_session_id(root, run_id), run_base=halted_run.halted_run_base(rd),
        stop_after=hrr.inherited_stop_after(root, rd),
    )
    delivered = deliver_script(ask_compose.compose_ask_script(**kwargs))
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(out / COMPOSED_SCRIPT_FILE, delivered.encode("utf-8"))
    asp.publish_bodies(out / PROMPTS_DIR, fragments)
    from coordinator_core.ops.dispatch_emit.ask_phase_children import ASK_CHILD_CEILING_BYTES

    children = [
        {"name": asp.manifest_name(key), "bytes": len(text.encode("utf-8")), "under_cap": len(text.encode("utf-8")) <= ASK_CHILD_CEILING_BYTES}
        for key, text in sorted(fragments.items())
        if asp.is_child_key(key)
    ]
    return {
        "bytes": len(delivered.encode("utf-8")),
        "staged": len(fragments) - len(children),
        "children": children,
        "worker_scope": {
            "plan": resume.plan_rel if resume else None,
            "rows": list(resume.incomplete) if resume else [],
            "kept": list(resume.kept) if resume else [],
            "agents": [kwargs["agent_type_host"]],
        },
    }


def _rebind_escrowed_token(root: Path, run_id: str, script_rel: str, sizing_rel: str, session_id: Optional[str]) -> None:
    """After `build` rewrote the run's resume script: when a token is escrowed for the run and does not admit the
    new script, re-mint it bound to that script (`run_token.bind_resume_token`), so an issued envelope never
    names a script that no longer exists. No escrow, or one that already admits it, writes nothing; nor does a
    token minted before the halt: no refire has issued an envelope, and a fresh mint would hold the stopped
    run's paths. The refire binds its own token. Never raises."""
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        held = run_token.escrowed(root, run_id)
        record = run_token._read_rec(root, run_id)
        if record is not None and run_token._predates_halt(root, record, (run_token._halted_status(),)):
            return
        if held and not run_token.admits(root, run_id, held, script_rel):
            run_token.bind_resume_token(root, run_id, script_rel, session_id=session_id, sizing_rel=sizing_rel)
    except (OSError, ValueError):
        pass


def build(root, run_id: str) -> Optional[dict]:
    """Compute the halted run's resume work and write its record; the record, or None when the run
    has no `halted` marker naming a sizing. A gate refusal is recorded as the verdict (no script)."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_gate import orphan_lookup_notes
    from coordinator_core.ops.dispatch_emit.op import _write_staged_prompt
    from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
    from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, SizingHandBack

    root = Path(root)
    rd = record_dir(root, run_id)
    marker = halted_run._read(rd)
    if not marker or marker.get("status") != STATUS_HALTED or not marker.get("sizing_rel"):
        return None
    sizing_rel = marker["sizing_rel"]
    plan_rel = marker.get(HALT_PLAN_FIELD)
    try:
        hrr.write_hint(root, sizing_rel, run_id)
    except OSError:
        pass  # the hint only serves a refire whose halted-run lookup stalls
    run_base = halted_run.halted_run_base(rd)
    session_id = hrr.recorded_session_id(root, run_id)
    stage_fire_id, stage_worker = _stage_identity(root, run_id)
    stop_after = hrr.inherited_stop_after(root, rd)

    # invariant: hashed before compose_ask_script, so a source changed mid-compose reads stale.
    workflow_text = hrr.workflow_text_sha256()
    provider_text = hrr.provider_prompt_sha256()
    revised_before = halted_run.revised_halt(rd)  # invariant: read before compose; a revise landing mid-compose reads stale
    verdict: dict = {}
    script_rel: Optional[str] = None
    fragments: dict = {}
    resume_plan_rel = None
    retry_not_before: Optional[float] = None
    try:
        with orphan_lookup_notes() as lookup_note:
            ask_sizing, resume = _read_resume_inputs(root, run_id, sizing_rel)
        resume_plan_rel = resume.plan_rel if resume else None
        verdict = {"ask_sizing": _jsonable(ask_sizing), "resume": _jsonable(resume), **lookup_note}
        target = rd / COMPOSED_SCRIPT_FILE
        prompts = rd / PROMPTS_DIR
        try:
            asp.verify(rd)
        except asp.StagedBodyRefused as exc:
            staged_refusal = exc
        else:
            staged_refusal = None
        kwargs = _compose_kwargs(
            root, rd, run_id, sizing_rel, fragments, ask_sizing, resume,
            session_id=session_id, run_base=run_base, stop_after=stop_after,
        )
        with _building(root, run_id):
            script = compose_ask_script(**kwargs)
            if staged_refusal is not None:
                # invariant: the prior script must be unavailable while its gate inputs are replaced.
                target.unlink(missing_ok=True)
                if not fragments:
                    raise staged_refusal
                asp.publish_bodies(prompts, fragments, _write_staged_prompt)
                restored = fragments
                fragments = {}
                script = compose_ask_script(**{**kwargs, "staged_out": fragments})
                if fragments and fragments != restored:
                    asp.publish_bodies(prompts, fragments, _write_staged_prompt)
                asp.verify(rd)
            elif fragments:
                asp.publish_bodies(prompts, fragments, _write_staged_prompt)
        atomic_write_bytes(target, deliver_script(script).encode("utf-8"))
        from coordinator_core.ops.dispatch_emit.ask_compose import script_carries_late_leg
        from coordinator_core.ops.dispatch_emit.requirements_ledger import write_late_leg_witness

        write_late_leg_witness(rd, script_carries_late_leg(stop_after))
        from coordinator_core.ops.dispatch_emit.emission_receipt import _write_emission_receipt

        _write_emission_receipt(target, resume_plan_rel or plan_rel, {}, {"session_id": session_id})
        script_rel = target.relative_to(root).as_posix()
        _rebind_escrowed_token(root, run_id, script_rel, sizing_rel, session_id)
    except asp.StagedBodyRefused as exc:
        fragments.clear()
        retry_not_before = time.time() + REFUSAL_BACKOFF_S
        verdict["halt"] = {
            "kind": "refusal", "reason": str(exc), "staged_body": exc.name, "staged_body_kind": exc.kind,
        }
    except (SizingFireRefused, SizingHandBack) as exc:
        verdict = {
            "refused": _jsonable(getattr(exc, "fields", None) or [str(exc)]),
            "halt": {"kind": type(exc).__name__, "reason": str(exc)},
        }
        retry_not_before = time.time() + REFUSAL_BACKOFF_S

    landed = _landed_state_sha(root, resume_plan_rel or plan_rel)
    effective_plan = hrr.resolve_fingerprint_plan(root, rd, sizing_rel)
    fingerprint = hrr.fingerprint_for_run(root, rd, sizing_rel, effective_plan, landed, workflow_text, provider_text)
    # invariant: fingerprint the ID captured before composition, even if the stage changed meanwhile.
    fingerprint["session_id"] = session_id
    fingerprint["revised_at"] = revised_before
    fingerprint["fire_id"] = stage_fire_id
    fingerprint["worker"] = stage_worker
    record = hrr.build_record(
        resume_plan_rel=effective_plan,
        composed_script_rel=script_rel,
        hoisted_fragments=asp.manifest_of(fragments),
        gate_verdict=verdict,
        landed_state_sha=landed,
        fingerprint=fingerprint,
        retry_not_before=retry_not_before,
        stop_after=stop_after,
    )
    hrr.write(rd, record)
    return record


def _plan_unchanged_since_compose(rd: Path, root: Path, stored: dict) -> bool:
    """True when the resume plan's bytes hash to the `plan_sha256` the record stored at compose; a record with no
    `plan_sha256` key, or a halt marker naming no sizing, is False. A run with no resolvable plan matches a stored None."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if "plan_sha256" not in stored:
        return False
    sizing_rel = (halted_run._read(rd) or {}).get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel:
        return False
    plan = hrr.resolve_fingerprint_plan(root, rd, sizing_rel)
    return stored["plan_sha256"] == hrr.fingerprint_of(root, plan, None, None)["plan_sha256"]


def _composed_by_running_engine(rd: Path, root: Path) -> bool:
    """True when `rd`'s resume record stamps the running engine's sha, the recorded session ID and the current embedded
    workflow text and installed provider prompt hashes, the run stage's current `fire_id` and `worker`, and the resume
    plan's current `plan_sha256` and the marker's current `revised_at` (a revise leaves the kept script stale; the
    next resume recomposes it); no record, a stalled read, another engine's stamp, or a missing or differing
    `session_id`, `fire_id`, `worker`, `workflow_text_sha256`, `provider_prompt_sha256`, `plan_sha256` or `revised_at` is False
    (the kept script is then stale)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    record = hrr.read(rd, hrr.JSON_READ_DEADLINE_MS)
    if not isinstance(record, dict):
        return False
    stored = record.get("fingerprint")
    if not isinstance(stored, dict) or not stored.get("engine_sha") or not stored.get("workflow_text_sha256") or not stored.get("provider_prompt_sha256"):
        return False
    if "fire_id" not in stored or "worker" not in stored:
        return False
    fire_id, worker = _stage_identity(root, rd.name)
    return (
        _plan_unchanged_since_compose(rd, root, stored)
        and stored["fire_id"] == fire_id
        and stored["worker"] == worker
        and stored.get("revised_at") == halted_run.revised_halt(rd)
        and stored["engine_sha"] == hrr.engine_sha()
        and stored["workflow_text_sha256"] == hrr.workflow_text_sha256()
        and stored["provider_prompt_sha256"] == hrr.provider_prompt_sha256()
        and stored.get("session_id") == hrr.recorded_session_id(root, rd.name)
    )


def recompose_script(root, run_id: str) -> tuple[Optional[str], str]:
    """The run script for a run that lost its scratch script, as ``(text, "")``; ``(None, reason)`` when
    it cannot be had (no halted marker, a gate refusal, an unreadable result). A readable
    ``COMPOSED_SCRIPT_FILE`` already under the run dir is reused when its staged bodies verify and
    the resume record matches the current inputs; a stale or missing
    record runs `build` inline, which persists the resume record, the receipt and that file
    (overwriting them). A pack-read stall retries once; a persisting one returns a reason starting
    ``STALL_REASON_PREFIX``, which a caller must read as retryable, not as a refusal. Call it only on a
    path that already lost its script."""
    root = Path(root)
    try:
        rd = record_dir(root, run_id)
        kept = rd / COMPOSED_SCRIPT_FILE
        if kept.is_file() and _composed_by_running_engine(rd, root):
            script = kept.read_text(encoding="utf-8")
            asp.verify(rd)
            return script, ""
    except (OSError, UnicodeDecodeError, asp.StagedBodyRefused):
        pass
    try:
        try:
            record = build(root, run_id)
        except PackReadDeadline:
            # `build`'s own retry re-raises a stall at once; one more pass runs its read-only leg under a fresh retry.
            try:
                record = build(root, run_id)
            except PackReadDeadline as exc:
                return None, f"{STALL_REASON_PREFIX} {exc}"
        if record is None:
            return None, "the run has no halted marker naming a sizing"
        rel = record.get("composed_script_rel")
        if not rel:
            halt = (record.get("gate_verdict") or {}).get("halt") or {}
            return None, str(halt.get("reason") or "the sizing gate refused the recompose")
        return (root / rel).read_text(encoding="utf-8"), ""
    except Exception as exc:  # noqa: BLE001 -- any recompose failure becomes the caller's named refusal; no test runs the real `build`
        return None, f"{type(exc).__name__}: {exc}"


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print("usage: halt_resume_build.py <root> <run_id> [<slot_file>]", file=sys.stderr)
        return 2
    from coordinator_core.ops import engine_children
    from coordinator_core.ops.dispatch_emit import halted_run

    slot = Path(argv[2]) if len(argv) == 3 and halted_run.is_build_slot(argv[2]) else None
    rd = record_dir(Path(argv[0]), argv[1])
    prior_owner = os.environ.get(engine_children.OWNER_ENV)
    owner = engine_children.adopt_self_as_owner()
    try:
        hrr.stamp_recompose_builder(rd, os.getpid())
        claimed_at = hrr.claim_stamp(rd)
        if slot is not None:
            halted_run.stamp_build_slot(slot, os.getpid())
        build(argv[0], argv[1])
        if claimed_at is not None:
            hrr.release_recompose_if(rd, claimed_at)
    except Exception as exc:  # noqa: BLE001 -- a detached child reports through the shared failures log
        from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

        record_child_failure(argv[0], __file__, exc=exc)
        return 1
    finally:
        engine_children.reap_owner(owner)
        if prior_owner is None:
            os.environ.pop(engine_children.OWNER_ENV, None)
        else:
            os.environ[engine_children.OWNER_ENV] = prior_owner
        if slot is not None:
            try:
                slot.unlink()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
