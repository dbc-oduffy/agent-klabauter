"""coordinator_core.ops.dispatch_emit.em_family -- the engine-set model family of the invoking EM.

`em_family(repo_root)` names the backend family of the EM session that is emitting or submitting;
`family_model(family, agent_type, pin)` is the one model an emitted step of that family may carry.
The engine's scoped S plan-author selection uses the numbered mid tier; other off-family pins follow the definition.
"""

from __future__ import annotations

import contextlib
import contextvars
from pathlib import Path
from typing import Generator, Optional

from coordinator_core.ops.workflow_fire.backends import BACKENDS

# invariant: the aliases the emitted `model:` literals accept; the claude column's fable and mythos tiers are not among them.
CLAUDE_EMITTABLE = ("haiku", "sonnet", "opus")


def interactive_em_family(repo_root: Optional[Path], claimed_sid: Optional[str] = None) -> Optional[tuple[str, str]]:
    """(session id, backend family) of the invoking interactive Muse, Grok or Claude EM, else None.

    A registered session's family comes first from its live, birth-verified registry row, whatever markers the env
    carries. Failing that, a Claude EM qualifies when its principal role is `em`, its env carries `CLAUDECODE` and no
    Codex marker, parent-session marker or worker marker; Claude and Codex markers together with no registration
    resolve None (see `mixed_markers_unresolved`). Muse and Grok qualify only through `_adopt_interactive_muse` / `_adopt_interactive_grok`, keyed on the
    session's own `MUSE_SESSION_ID` / `GROK_SESSION_ID`. The family comes from the session's registry
    row provider, else `COORDINATOR_AGENT_PROVIDER`, and must be a member of BACKENDS; a Grok EM with
    neither names `grok`, a Muse EM stays unresolved. A `claimed_sid` must equal the invoking session."""
    from coordinator_core.session.caller_env import effective_caller_env

    carried = effective_caller_env()
    from coordinator_core.ops.workflow_fire import authority

    for key, adopt, default in (
        ("MUSE_SESSION_ID", authority._adopt_interactive_muse, None),
        ("GROK_SESSION_ID", authority._adopt_interactive_grok, "grok"),
        ("ANTIGRAVITY_CONVERSATION_ID", authority._adopt_interactive_agy, "agy"),
    ):
        if not carried.get(key):
            continue
        principal = authority.caller_principal(str(repo_root) if repo_root else None)
        if principal.role != "em":
            principal = adopt(principal)
        if principal.role != "em" or not principal.session_id or (claimed_sid is not None and claimed_sid != principal.session_id):
            continue
        if principal.env.get(key) is None:
            continue
        try:
            from coordinator_core.session import host_session_registry

            row = host_session_registry.lookup(principal.session_id)
        except (ImportError, OSError, ValueError, TypeError):
            row = None
        for candidate in (row.get("provider") if isinstance(row, dict) else None, principal.env.get("COORDINATOR_AGENT_PROVIDER"), default):
            if isinstance(candidate, str) and candidate in BACKENDS:
                return principal.session_id, candidate
    if _has_claude_marker(carried):
        principal = authority.caller_principal(str(repo_root) if repo_root else None)
        env = principal.env
        if (principal.role == "em" and principal.session_id
                and (claimed_sid is None or claimed_sid == principal.session_id)):
            registered = _registered_family(principal.session_id)
            if registered is not None:
                return principal.session_id, registered
            if (env.get("CLAUDECODE") and not _has_codex_marker(carried)
                    and not env.get("COORDINATOR_PARENT_SESSION_ID") and not authority._explicit_worker_marker(env)):
                return principal.session_id, "claude"
    return None


def _has_claude_marker(env: dict) -> bool:
    return bool(env.get("CLAUDECODE") or env.get("CLAUDE_CODE_SESSION_ID"))


def _has_codex_marker(env: dict) -> bool:
    return bool(env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"))


def _registered_family(session_id: str) -> Optional[str]:
    """The backend family of the session's live, birth-verified registry row, else None."""
    try:
        from coordinator_core.session import host_session_registry

        row = host_session_registry.lookup(session_id)
    except (ImportError, OSError, ValueError, TypeError):
        return None
    provider = row.get("provider") if isinstance(row, dict) else None
    return provider if isinstance(provider, str) and provider in BACKENDS else None


MIXED_MARKERS_REFUSAL = (
    "mixed-host-markers: the environment carries both Claude and Codex session markers and no birth-verified "
    "registration names the caller's family; register the session natively or pass caller and backend explicitly."
)


def mixed_markers_unresolved(repo_root: Optional[Path]) -> Optional[str]:
    """MIXED_MARKERS_REFUSAL when the env carries Claude and Codex markers together and `em_family` resolves no
    registered family; None otherwise. A verified registration always wins over the markers, so it never refuses."""
    from coordinator_core.session.caller_env import effective_caller_env

    carried = effective_caller_env()
    if not (_has_claude_marker(carried) and _has_codex_marker(carried)):
        return None
    return MIXED_MARKERS_REFUSAL if em_family(repo_root) is None else None


def em_family(repo_root: Optional[Path]) -> Optional[str]:
    """Backend family of the invoking EM session, from the session and never from a caller parameter; None when no EM resolves.

    Order: an interactive Muse, Grok or Claude EM; a launcher-spawned headless EM whose grant binds
    `COORDINATOR_SESSION_ID`; a registered native Codex thread EM. Inside `family_scope` one resolution per repo root is reused."""
    memo = _FAMILY_MEMO.get()
    if memo is None:
        return _resolve_em_family(repo_root)
    key = str(repo_root) if repo_root else ""
    if key not in memo:
        memo[key] = _resolve_em_family(repo_root)
    return memo[key]


_FAMILY_MEMO: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("em_family_memo", default=None)


@contextlib.contextmanager
def family_scope() -> Generator[None, None, None]:
    """Reuse one `em_family` resolution per repo root for the block (one emit or compose, whose caller does not change); nested scopes share the outer one."""
    if _FAMILY_MEMO.get() is not None:
        yield
        return
    token = _FAMILY_MEMO.set({})
    try:
        yield
    finally:
        _FAMILY_MEMO.reset(token)


def _resolve_em_family(repo_root: Optional[Path]) -> Optional[str]:
    interactive = interactive_em_family(repo_root)
    if interactive is not None:
        return interactive[1]
    from coordinator_core.ops.workflow_fire.headless_em_grant import (
        HEADLESS_EM_FAMILIES,
        HEADLESS_EM_TOKEN_ENV,
        headless_em_grant_matches,
    )
    from coordinator_core.session.caller_env import effective_caller_env

    env = effective_caller_env()
    sid = env.get("COORDINATOR_SESSION_ID")
    has_sid = isinstance(sid, str) and bool(sid.strip())
    if has_sid:
        granted = next((f for f in HEADLESS_EM_FAMILIES if headless_em_grant_matches(env, sid, f) and f in BACKENDS), None)
        if granted is not None or env.get(HEADLESS_EM_TOKEN_ENV):
            return granted
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        from coordinator_core.ops.workflow_fire.authority import caller_principal

        principal = caller_principal(str(repo_root) if repo_root else None)
        thread = principal.env.get("CODEX_THREAD_ID")
        if (thread and principal.session_id == thread and principal.role == "em"
                and (not has_sid or sid == thread)):
            return "codex"
    return None


_RECORDED_FAMILY: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("recorded_em_family", default=None)


@contextlib.contextmanager
def bind_recorded_family(family: Optional[str]) -> Generator[None, None, None]:
    """Bind the family recorded for the submitting EM for the in-process block; None binds nothing.

    Raises ValueError for a family outside BACKENDS. The binding is in-process only: a spawned child never sees it."""
    if family is None:
        yield
        return
    if family not in BACKENDS:
        raise ValueError(f"unknown family {family!r}; known: {', '.join(BACKENDS)}")
    token = _RECORDED_FAMILY.set(family)
    try:
        yield
    finally:
        _RECORDED_FAMILY.reset(token)


def recorded_family() -> Optional[str]:
    """The family bound by `bind_recorded_family` in this context, else None."""
    return _RECORDED_FAMILY.get()


def host_family() -> Optional[str]:
    """`claude` when the session env carries a Claude Code host marker and no Codex marker, else None.

    The fallback family for an emit with no resolved EM family; it reads the same markers as `interactive_em_family`."""
    from coordinator_core.session.caller_env import effective_caller_env

    carried = effective_caller_env()
    has_claude = bool(carried.get("CLAUDECODE") or carried.get("CLAUDE_CODE_SESSION_ID"))
    has_codex = bool(carried.get("CODEX_THREAD_ID") or carried.get("CODEX_SESSION_ID"))
    if has_claude and not has_codex:
        return "claude"
    return None


def _family_models(family: str) -> frozenset[str]:
    from coordinator_core.agent_pipe import model_tiers

    return frozenset(
        cell for n in model_tiers.TIER_NUMBERS if (cell := model_tiers._TABLE["tiers"][str(n)].get(family)) is not None
    )


def is_known_model(model: Optional[str]) -> bool:
    """True when `model` is a model of some backend family per model-tiers.json or a CLAUDE_EMITTABLE name."""
    name = model.strip().lower() if isinstance(model, str) else ""
    return bool(name) and (name in CLAUDE_EMITTABLE or any(name in _family_models(f) for f in BACKENDS))


def family_model(family: str, agent_type: str, pin: Optional[str] = None) -> str:
    """The model an emitted step of `family` carries for `agent_type`.

    `pin` (a table or agent-file model) is honoured only when it is a model of `family` per model-tiers.json,
    and for claude only when it is one of CLAUDE_EMITTABLE; otherwise `model_for_agent(family, agent_type)`,
    with claude's fable and mythos tiers capped to `opus`. The internally selected S planner's admitted Sonnet
    pin resolves to tier 2 in its family. Raises ValueError for an unknown family."""
    from coordinator_core.agent_pipe.model_tiers import model_for_agent
    from coordinator_core.ops.dispatch_emit.small_ask_lane import s_plan_author_model_for_family

    if family not in BACKENDS:
        raise ValueError(f"unknown family {family!r}; known: {', '.join(BACKENDS)}")
    selected = s_plan_author_model_for_family(family, agent_type, pin)
    if selected is not None:
        return selected
    pinned = pin.strip().lower() if isinstance(pin, str) else ""
    if family == "claude":
        if pinned in CLAUDE_EMITTABLE:
            return pinned
        model = model_for_agent("claude", agent_type)
        return model if model in CLAUDE_EMITTABLE else "opus"
    if pinned and pinned in _family_models(family):
        return pinned
    return model_for_agent(family, agent_type)
