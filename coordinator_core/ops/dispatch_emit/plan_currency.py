"""Currency of an existing plan a refired ask would resume: one in-process prep-gate pass, no subprocess."""
from __future__ import annotations

import contextlib
import copy
import os
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

#: The prep-gate verdict that means the plan needs no upgrade before its open rows stage.
_DECENT_VERDICT = "PREPPED"

#: The verdict memo of the open `currency_memo()` scope, keyed (root, plan_rel, mtime_ns, size); None outside one.
_VERDICTS: ContextVar[dict | None] = ContextVar("plan_currency_memo", default=None)


@contextlib.contextmanager
def currency_memo() -> Iterator[None]:
    """Scope in which `assess` runs the prep gate once per plan file state.

    Per-submit only, never process-wide: the gate also reads the rulings, the sizing and cited files, and no
    stat key of the plan alone says those are unchanged; the ruling verdict itself is cached across submits
    in `rulings.gate.gate_text`. Re-entry joins the open scope."""
    if _VERDICTS.get() is not None:
        yield
        return
    token = _VERDICTS.set({})
    try:
        yield
    finally:
        _VERDICTS.reset(token)


def assess(repo_root: str | Path, plan_rel: str) -> dict[str, Any]:
    """`{decent, findings}` for the plan at `plan_rel`.

    `decent` is True only when `plan.prep_gate` reads `PREPPED`; `findings` are the gate's failing classes
    and message (empty when decent). A plan the gate cannot read is not decent, with the cause as the
    finding: the caller upgrades it in-run and never halts on it. Inside `currency_memo()` the verdict is
    reused while the plan file keeps its (mtime_ns, size).
    """
    memo = _VERDICTS.get()
    if memo is None:
        return _assess(repo_root, plan_rel)
    try:
        st = os.stat(Path(repo_root) / plan_rel)
        key: tuple | None = (str(repo_root), plan_rel, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and key in memo:
        return copy.deepcopy(memo[key])
    verdict = _assess(repo_root, plan_rel)
    if key is not None:
        memo[key] = copy.deepcopy(verdict)
    return verdict


def _assess(repo_root: str | Path, plan_rel: str) -> dict[str, Any]:
    from coordinator_core.ops.plan_prep_gate import prep_gate_with_text

    try:
        reply, _text = prep_gate_with_text(plan_rel, Path(repo_root))
    except (OSError, ValueError) as exc:
        return {"decent": False, "findings": [f"plan unreadable: {exc}"]}
    if reply.get("verdict") == _DECENT_VERDICT:
        return {"decent": True, "findings": []}
    classes = reply.get("classes") or {}
    findings = [
        f"{name}: {v.get('detail') or v.get('kind') or v.get('status')}"
        for name, v in classes.items()
        if isinstance(v, dict) and v.get("status") != "OK"
    ]
    message = str(reply.get("message") or "").strip()
    if message:
        findings.append(message)
    return {"decent": False, "findings": findings or [f"prep gate verdict {reply.get('verdict')!r}"]}
