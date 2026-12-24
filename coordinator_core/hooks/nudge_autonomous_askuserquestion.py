"""
coordinator_core.hooks.nudge_autonomous_askuserquestion — PreToolUse(AskUserQuestion)
advisory hook op.

Purpose: warm-door counterpart of coordinator-content-repo's
`coordinator/hooks/scripts/nudge-autonomous-askuserquestion.py` — the FIRST hot-path
reconstructable unit built against `docs/reference/warm-hook-migration.md` (C1's
classification table), and the worked example this plan's C3 replicates across the
remaining candidates. Fires the standing ask-bar advisory ("break-class is yours to
decide and report, not to ask") whenever the resolved posture is "default"/
"substrate-free", or an autonomous-run sentinel is present for the calling session.
In every posture it also names the scratch files the question text cites, with
the call that copies each into the repo. Advisory only — always "allow", never
blocks.

Two independent obligations this op discharges (per its dispatch brief, staff-eng
finding 6): ROUTABILITY is satisfied by registering under the `hooks.` prefix alone
(`warm.hook_http.op_for_path` short-circuits on that prefix and never calls
`_is_compute_only` for it); AUTHZ CLASSIFICATION is a second, independent obligation
for the op's own dispatch-time authorization — added to
`coordinator_core/authz/classification.py` deliberately, not because routing needs it.

`params` reaches this op in either shape a `hooks.*` handler receives —
wrapped as `params["payload"]` by both engine doors, flat by the cold chain;
`_envelope.payload_of` reads both. Every input is read from that payload —
the shape `warm/hook_http.py :: payload_from_event` builds from the fired
event on the wrapped door — and NEVER from this process's own `os.environ`: the resident engine serves ~50 concurrent
sessions, and its own environment belongs to none of them (see `hook_http`'s own
module docstring, obligation 2, and `ops/warm_guard_evaluate.py`'s docstring for the
established precedent this op follows). In particular the source script's
`COORDINATOR_AUTONOMOUS_ASK_OK=1` bypass is read here from `payload["env"]`, not
`os.environ.get(...)`. CLOSED 2026-09-02: the var is named in
`hook_http.FORWARDED_ENV_NAMES` and threads end-to-end. `COORDINATOR_*`-shaped but
outside all four `FORWARDED_ENV_PREFIXES`, it was dropped after the header arrived —
naming convention is not membership, in either direction.

Posture resolution is a deliberately narrower port than the source script's
`_posture.py`: that module walks upward from a resolved consuming-repo root for
`coordinator.local.md`, then falls back to `~/.claude/coordinator-identity.yaml`.
This op reads `payload["cwd"]` (a caller-supplied fact already on the event, never
an ambient walk from this process's own cwd) for the first rung and the same
identity file for the second, both fail-open to "precision" on any read failure —
the DIRECTION that matters (module docstring's "fail-open direction is
load-bearing"). The posture rung does not perform the `.git`-upward walk `_engine_root
._session_repo_root` does; a `cwd` that is not itself the repo root degrades this
rung to a miss (falls through to the identity-file rung, then to "precision"),
never to a wrong non-"precision" answer.

Spec backlink: docs/plans/2026-08-31-the-hook-category-stops-paying-an-interpreter-start.md
(chunk C2); docs/reference/warm-hook-migration.md (candidate-selection input).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from coordinator_core.ipc import register_op
from coordinator_core.hooks._envelope import allow_advisory, no_advisory, payload_of
from coordinator_core.session.autonomous_sentinel import sentinel_read_path

_VALID_POSTURES = frozenset({"precision", "default", "substrate-free"})
_FAIL_OPEN_POSTURE = "precision"

_NUDGE_ANCHOR = (
    "coordinator/docs/wiki/coordinator-tripwires/"
    "an-em-asking-the-pm-a-break-class-question.md"
)

_ADVISORY_PREFIX_KEY = "engagement_posture"


def _extract_key_from_lines(lines, key: str) -> Optional[str]:
    prefix = key + ":"
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(prefix):
            value = stripped[len(prefix):].strip()
            if "#" in value:
                value = value.split("#", 1)[0].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if value:
                return value
    return None


def _read_key_from_file(path: str, key: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return None
    return _extract_key_from_lines(lines, key)


def _resolve_posture(cwd: str, env: Mapping) -> str:
    """Fail-open posture resolution: `<cwd>/coordinator.local.md` frontmatter,
    then the identity file under the coordinator-content-repo home order, then "precision".

    `cwd` is the caller-supplied fact off the payload — never this process's own
    working directory. `env` is REQUIRED (no default): the identity-file rung
    mirrors coordinator-content-repo's `_posture.py :: _resolve_posture`
    (`os.environ.get("CLAUDE_HOME") or Path.home()`) but reads `env["CLAUDE_HOME"]`
    from the caller-supplied payload mapping, never this process's own
    `os.environ` — the resident engine serves ~50 concurrent sessions, and its own
    environment belongs to none of them. A `CLAUDE_HOME` that is missing, empty, or
    not an absolute path counts as unset and falls through to `Path.home()` (the
    engine host's own home, a fixed machine fact) — never to a cwd-relative read,
    since a relative `CLAUDE_HOME` would resolve against coordinator-content-repo's hook process's
    cwd, which this engine does not share.
    """
    if cwd:
        value = _read_key_from_file(
            os.path.join(cwd, "coordinator.local.md"), _ADVISORY_PREFIX_KEY
        )
        if value in _VALID_POSTURES:
            return value

    claude_home = env.get("CLAUDE_HOME") if isinstance(env, Mapping) else None
    if not (isinstance(claude_home, str) and claude_home and os.path.isabs(claude_home)):
        claude_home = str(Path.home())

    identity_path = os.path.join(claude_home, ".claude", "coordinator-identity.yaml")
    value = _read_key_from_file(identity_path, _ADVISORY_PREFIX_KEY)
    if value in _VALID_POSTURES:
        return value

    return _FAIL_OPEN_POSTURE


def _compose_advisory(posture: str) -> str:
    return (
        f"posture={posture}: break-class (approach/naming) decide+report; "
        "direction-class (scope/priority) ask; renders no verdict. "
        f"See {_NUDGE_ANCHOR}."
    )


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _citation_advisory(payload: Mapping) -> Optional[str]:
    """Scratch files the question text cites; None without a repo root or on any error."""
    try:
        cwd = payload.get("cwd")
        tool_input = payload.get("tool_input")
        if not (isinstance(cwd, str) and cwd and isinstance(tool_input, Mapping)):
            return None
        text = "\n".join(_strings(tool_input.get("questions")))
        if not text:
            return None
        from coordinator_core.git.repo_root import show_toplevel
        from coordinator_core.session import scratch_citations

        root = show_toplevel(cwd=cwd)
        if not root:
            return None
        return scratch_citations.advisory("pm-question", text, Path(root))
    except Exception:
        return None


@register_op("hooks.nudge_autonomous_askuserquestion")
def _handler(params: dict, repo_root=None) -> dict:
    """PreToolUse(AskUserQuestion) advisory: name scratch files the question cites,
    and nudge the EM off AskUserQuestion for break-class/engineering-approach
    decisions at a firing posture. The citation part applies in every posture and
    in every suppression case below.

    `payload_of(params)` reads either shape `params` reaches this handler in —
    wrapped as `params["payload"]` (the dict `warm/hook_http.py ::
    payload_from_event` builds from the fired event) or flat, from the cold
    chain. Every input this handler reads — `agent_id`, `env`, `session_id`,
    `cwd` — comes from that payload, never from `os.environ` or this
    process's own `cwd`.

    Returns `no_advisory()` when neither part has anything to say, else
    `allow_advisory("PreToolUse", <text>)`.
    """
    payload = payload_of(params)
    parts = [p for p in (_citation_advisory(payload), _posture_nudge(payload)) if p]
    if not parts:
        return no_advisory()
    return allow_advisory("PreToolUse", "\n\n".join(parts))


def _posture_nudge(payload: Mapping) -> Optional[str]:
    """The ask-bar nudge text, or None when suppressed.

    Suppression conditions (verbatim order from the source script):
      1. `agent_id` present — a delegated worker's ask is not the EM's own halting
         decision (subagent fire).
      2. `payload["env"]["COORDINATOR_AUTONOMOUS_ASK_OK"] == "1"` — a pre-flight
         declaration of a legitimate irreversible ask (see module docstring for the
         env-threading gap this depends on).
      3. `session_id` absent/unresolvable — fail-open, inert.
      4. Neither the autonomous-run sentinel for this session nor a
         "default"/"substrate-free" resolved posture — inert.
    """
    if payload.get("agent_id"):
        return None

    env = payload.get("env")
    if not isinstance(env, Mapping):
        env = {}
    if env.get("COORDINATOR_AUTONOMOUS_ASK_OK") == "1":
        return None

    session_id = payload.get("session_id") or ""
    if not isinstance(session_id, str) or not session_id:
        return None

    try:
        read_path = sentinel_read_path(session_id)
        sentinel_present = read_path is not None and read_path.is_file()
    except Exception:
        sentinel_present = False

    cwd = payload.get("cwd") or ""
    if not isinstance(cwd, str):
        cwd = ""
    try:
        posture = _resolve_posture(cwd, env)
    except Exception:
        posture = _FAIL_OPEN_POSTURE

    if not sentinel_present and posture not in ("default", "substrate-free"):
        return None

    return _compose_advisory(posture)
