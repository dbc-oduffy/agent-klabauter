"""
coordinator_core.ops.plan_reapprove_reviewed_body — JSON-RPC
"plan.reapprove_reviewed_body" operation.

Purpose: rebind ``approved_body_sha`` of an ``approved`` plan to its live body when an
approving review was recorded over exactly those bytes. ``plan.readiness_verdict`` calls
``record_review_pins`` with the plan text it already read and appends, for the last review when
it approves and names an existing ledger sidecar, one pin ``{plan, review_sidecar, reviewer, verdict, body_sha,
at}`` to ``.coordinator-local/plan-review-pins.jsonl``; ``body_sha`` is the engine's
``approval_body_sha`` of that text, never the reviewer's word. This op rebinds only against
that pin. The sidecar must exist, carry a ``review_receipt`` frontmatter block with an
``agent_type`` (stamped by ``provision-sidecar``; a presence check on frontmatter text, not a
signature, so a hand-written block passes it), and equal
``reviewed_body_sha`` when it carries one; the verdict and reviewer come from the caller's ``reviews`` param.

Wire params:
    plan           (str, required) — repo-relative or absolute plan path (alias ``plan_path``).
    review_sidecar (str, optional) — narrow the pin lookup to this sidecar; absent, the newest
                                     pin for the plan decides.

Reply fields:
    {"plan": str, "review_sidecar": str|None, "outcome": "rebound"|"already-ok"|"refused",
     "message": str, "approved_body_sha_before": str|None,
     "approved_body_sha_after": str|None, "witness_row": dict|None}

A refusal is a REPLY, not an exception, and leaves every byte untouched. A rebind appends
``{plan, review_sidecar, reviewer, verdict, pin_at, old_sha, new_sha, at}`` to
``state/plan-approval-rebinds.jsonl`` only after the plan write succeeds; a failed plan write
leaves the plan and the ledger unchanged (the error propagates).

Negative-spec:
  - Does NOT rebind without a pin whose approving verdict, existing receipted sidecar and
    ``body_sha`` equal the live body's ``approval_body_sha``; a body edited after the pin is refused.
  - Does NOT touch an ``executing`` plan (route: ``review-exec-auth-stamp restamp``) or a plan
    whose status is not ``approved``, and does NOT stamp an absent ``approved_body_sha``.
  - Does NOT rewrite any approval store or witness row, commit, flip ``status`` or spawn.
  - Does NOT extend ``plan.reapprove_mechanical_tags``.
"""

from __future__ import annotations

MUTATES = ["docs/plans/*.md", "state/plan-approval-rebinds.jsonl"]
GENERATES: list = []

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from coordinator_core.atomic_append import append_line
from coordinator_core.frontmatter.primitives import (
    APPROVED_BODY_OK,
    approval_body_sha,
    check_approved_body,
    read_fm_field_unquoted,
    split_frontmatter,
    stamp_approved_body_sha,
)
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops._param_alias import aliased_param, spellings
from coordinator_core.ops._path_guard import contained_path

#: Review verdicts (compared lower-cased) that count as an approval.
APPROVING_VERDICTS = frozenset({"approve", "approved", "approved-with-concerns"})

PINS_REL = ".coordinator-local/plan-review-pins.jsonl"
WITNESS_REL = "state/plan-approval-rebinds.jsonl"


def is_approving(verdict: Any) -> bool:
    return isinstance(verdict, str) and verdict.strip().lower() in APPROVING_VERDICTS


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sidecar_path(worktree_root: Path, sidecar: str) -> Path:
    p = Path(sidecar.strip())
    return p if p.is_absolute() else worktree_root / p


def _sidecar_key(worktree_root: Path, sidecar: str) -> str:
    """The form a sidecar is recorded and compared in: repo-relative posix when inside the
    worktree, else the absolute path."""
    p = _sidecar_path(worktree_root, sidecar)
    try:
        return p.resolve().relative_to(worktree_root.resolve()).as_posix()
    except (ValueError, OSError):
        return p.as_posix()


def _contained_sidecar(worktree_root: Path, sidecar: str) -> Optional[Path]:
    """The sidecar's resolved path when it lies inside the worktree, else ``None``."""
    return contained_path(_sidecar_path(worktree_root, sidecar), [worktree_root])


def _append(sink: Path, row: dict) -> None:
    sink.parent.mkdir(parents=True, exist_ok=True)
    append_line(sink, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))


def record_review_pins(
    worktree_root: Path, plan_rel: str, plan_text: str, reviews: List[dict]
) -> None:
    """Append one pin for the LAST review when it approves and names an existing ledger sidecar.

    ``plan_text`` is the text the caller already read; ``body_sha`` is its
    ``approval_body_sha``. Raises ``OSError`` when the append fails; the
    caller reports it and never lets it change a verdict."""
    body_sha = approval_body_sha(plan_text)
    if body_sha is None or not reviews:
        return
    review = reviews[-1]
    if not isinstance(review, dict) or not is_approving(review.get("verdict")):
        return
    ledger = review.get("ledger")
    if not isinstance(ledger, str) or not ledger.strip():
        return
    inside = _contained_sidecar(worktree_root, ledger)
    if inside is None or not inside.is_file():
        return
    _append(worktree_root / PINS_REL, {
        "plan": plan_rel,
        "review_sidecar": _sidecar_key(worktree_root, ledger),
        "reviewer": str(review.get("reviewer", "")),
        "verdict": str(review.get("verdict")).strip(),
        "body_sha": body_sha,
        "at": _now(),
    })


def _read_pins(worktree_root: Path, plan_rel: str, sidecar_key: Optional[str]) -> List[dict]:
    path = worktree_root / PINS_REL
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    pins: List[dict] = []
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("plan") != plan_rel:
            continue
        if sidecar_key is not None and row.get("review_sidecar") != sidecar_key:
            continue
        pins.append(row)
    return pins


def _sidecar_reviewed_sha(sidecar: Path) -> Optional[str]:
    try:
        split = split_frontmatter(sidecar.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if split is None:
        return None
    return read_fm_field_unquoted(split.fm_text, "reviewed_body_sha") or None


#: Sidecar ``status`` values that contradict an approving pin.
REFUSING_SIDECAR_STATUSES = frozenset({"blocked", "reject", "rejected", "fail", "failed", "not-ready", "not_ready"})


def _sidecar_status(sidecar: Path) -> Optional[str]:
    """Lower-cased frontmatter ``status`` of the sidecar, ``None`` when absent."""
    try:
        split = split_frontmatter(sidecar.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if split is None:
        return None
    return (read_fm_field_unquoted(split.fm_text, "status") or "").strip().lower() or None


def _sidecar_receipt_agent_type(sidecar: Path) -> Optional[str]:
    """``agent_type`` of the sidecar's ``review_receipt`` frontmatter block, the stamp
    ``provision-sidecar`` splices at dispatch; ``None`` when the block or the field is absent."""
    try:
        split = split_frontmatter(sidecar.read_text(encoding="utf-8", errors="replace"))
        fm = yaml.safe_load(split.fm_text) if split is not None else None
    except (OSError, yaml.YAMLError):
        return None
    receipt = fm.get("review_receipt") if isinstance(fm, dict) else None
    agent_type = receipt.get("agent_type") if isinstance(receipt, dict) else None
    return agent_type.strip() if isinstance(agent_type, str) and agent_type.strip() else None


def _restore_if_unchanged(
    worktree_root: Path, plan_path: Path, plan_rel: str, old_text: str, new_text: str
) -> bool:
    """Put ``old_text`` back through ``locked_rmw`` only while the file still holds ``new_text``."""
    def undo(current: str) -> str:
        if current != new_text:
            raise MutateAbort(f"{plan_rel} changed since the rebind; not restored")
        return old_text

    try:
        locked_rmw(plan_path, undo, repo_root=worktree_root)
    except (MutateAbort, LockTimeout, OSError):
        return False
    return True


def reapprove_reviewed_body(
    worktree_root: Path, plan_rel: str, review_sidecar_rel: Optional[str]
) -> dict:
    """Rebind ``approved_body_sha`` of ``plan_rel`` from an approving review pin. See module
    docstring; a refusal is the reply's ``outcome``, never an exception."""
    worktree_root = Path(worktree_root)
    plan_path = worktree_root / plan_rel
    key = _sidecar_key(worktree_root, review_sidecar_rel) if review_sidecar_rel else None
    state: Dict[str, Any] = {
        "before": None, "after": None, "sidecar": None, "witness": None, "outcome": None,
    }

    def mutate(old_text: str) -> str:
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(f"no parseable YAML frontmatter in {plan_rel}")
        stamped = read_fm_field_unquoted(split.fm_text, "approved_body_sha")
        state["before"] = stamped or None
        status = (read_fm_field_unquoted(split.fm_text, "status") or "").lower()
        if status == "executing":
            raise MutateAbort(
                "plan is executing: run `review-exec-auth-stamp restamp <plan> --by <reviewer> "
                "--reason <text>`"
            )
        if status != "approved":
            raise MutateAbort(f"plan status is {status or 'absent'!r}, not 'approved'; nothing to rebind")
        if not stamped:
            raise MutateAbort("approved_body_sha absent: the approval stamp is not a rebind; run plan approval")
        if check_approved_body(old_text)[0] == APPROVED_BODY_OK:
            state["outcome"] = "already-ok"
            state["after"] = stamped
            return old_text

        live = approval_body_sha(old_text)
        pins = _read_pins(worktree_root, plan_rel, key)
        if not pins:
            raise MutateAbort(
                "no approving review pin recorded for this plan"
                + (f" and sidecar {key}" if key else "")
                + "; run plan review so plan.readiness_verdict records one"
            )
        pin = pins[-1]
        pin_sidecar = pin.get("review_sidecar")
        state["sidecar"] = pin_sidecar if isinstance(pin_sidecar, str) else None
        if not is_approving(pin.get("verdict")):
            raise MutateAbort(f"newest pin verdict {pin.get('verdict')!r} is not an approval")
        if isinstance(pin_sidecar, str) and _contained_sidecar(worktree_root, pin_sidecar) is None:
            raise MutateAbort(f"review sidecar {pin_sidecar!r} lies outside the worktree")
        if not isinstance(pin_sidecar, str) or not _sidecar_path(worktree_root, pin_sidecar).is_file():
            raise MutateAbort(f"review sidecar {pin_sidecar!r} no longer exists")
        pinned = str(pin.get("body_sha") or "").lower()
        if not live or pinned != live:
            raise MutateAbort(
                f"body changed after the approving review (reviewed {pinned[:12] or '?'}, "
                f"now {(live or '?')[:12]}); re-run plan review"
            )
        reviewed = _sidecar_reviewed_sha(_sidecar_path(worktree_root, pin_sidecar))
        if reviewed is not None and reviewed.lower() != live:
            raise MutateAbort(
                f"sidecar reviewed_body_sha {reviewed[:12]} differs from the live body {live[:12]}"
            )
        if _sidecar_receipt_agent_type(_sidecar_path(worktree_root, pin_sidecar)) is None:
            raise MutateAbort(
                f"review sidecar {pin_sidecar} carries no review_receipt with an agent_type: "
                "the verdict is not authenticated; run the review through a provisioned sidecar"
            )
        side_status = _sidecar_status(_sidecar_path(worktree_root, pin_sidecar))
        if side_status in REFUSING_SIDECAR_STATUSES:
            raise MutateAbort(
                f"review sidecar {pin_sidecar} status is {side_status!r}, contradicting the approving pin"
            )
        new_text = stamp_approved_body_sha(old_text)
        if check_approved_body(new_text)[0] != APPROVED_BODY_OK:
            raise MutateAbort("rebind did not produce an ok approved_body_sha; file untouched")
        witness = {
            "plan": plan_rel,
            "review_sidecar": pin_sidecar,
            "reviewer": pin.get("reviewer"),
            "verdict": pin.get("verdict"),
            "pin_at": pin.get("at"),
            "old_sha": stamped,
            "new_sha": live,
            "at": _now(),
        }
        state.update(outcome="rebound", after=live, witness=witness, old_text=old_text, new_text=new_text)
        return new_text

    reply: Dict[str, Any] = {"plan": plan_rel}
    try:
        locked_rmw(plan_path, mutate, repo_root=worktree_root)
    except FileNotFoundError:
        raise ValueError(f"no such plan: {plan_rel}")
    except LockTimeout as exc:
        raise ValueError(f"timed out waiting for the file lock on {plan_rel}: {exc}")
    except MutateAbort as exc:
        return {
            **reply,
            "review_sidecar": state["sidecar"],
            "outcome": "refused",
            "message": exc.args[0] if exc.args else "mutation aborted",
            "approved_body_sha_before": state["before"],
            "approved_body_sha_after": None,
            "witness_row": None,
        }
    rebound = state["outcome"] == "rebound"
    if rebound:
        try:
            _append(worktree_root / WITNESS_REL, state["witness"])
        except OSError as exc:
            restored = _restore_if_unchanged(
                worktree_root, plan_path, plan_rel, state["old_text"], state["new_text"]
            )
            return {
                **reply,
                "review_sidecar": state["sidecar"],
                "outcome": "refused",
                "message": (
                    f"witness row could not be appended ({exc}); "
                    + ("the plan rebind was rolled back" if restored
                       else "the plan changed meanwhile and was left as is")
                ),
                "approved_body_sha_before": state["before"],
                "approved_body_sha_after": None,
                "witness_row": None,
            }
    return {
        **reply,
        "review_sidecar": state["sidecar"],
        "outcome": state["outcome"],
        "message": (
            "approved_body_sha rebound to the reviewed body"
            if rebound
            else "approved_body_sha already matches the body"
        ),
        "approved_body_sha_before": state["before"],
        "approved_body_sha_after": state["after"],
        "witness_row": state["witness"],
    }


@register_op("plan.reapprove_reviewed_body")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "plan.reapprove_reviewed_body" handler. See module docstring."""
    if repo_root is None:
        raise ValueError("plan.reapprove_reviewed_body requires a resolved repo_root")
    unknown = set(params) - {"plan", "plan_path", "review_sidecar"}
    if unknown:
        raise ValueError(
            f"unknown params {sorted(unknown)}; valid: {spellings('plan', 'plan_path')}, review_sidecar"
        )
    raw_plan = aliased_param(params, "plan", "plan_path")
    if not isinstance(raw_plan, str) or not raw_plan.strip():
        raise ValueError(
            f"{spellings('plan', 'plan_path')} must be a non-empty string naming one plan file"
        )
    sidecar = params.get("review_sidecar")
    if sidecar is not None and (not isinstance(sidecar, str) or not sidecar.strip()):
        raise ValueError("review_sidecar must be a non-empty string when given")

    worktree_root = Path(main_worktree_root(repo_root))
    candidate = Path(raw_plan.strip())
    if not candidate.is_absolute():
        candidate = worktree_root / candidate
    if contained_path(candidate, [worktree_root]) is None:
        raise ValueError(f"plan escapes the resolved worktree: {raw_plan!r}")
    try:
        rel = candidate.relative_to(worktree_root).as_posix()
    except ValueError:  # pragma: no cover - contained_path already refused this
        rel = candidate.as_posix()
    return reapprove_reviewed_body(worktree_root, rel, sidecar.strip() if sidecar else None)
