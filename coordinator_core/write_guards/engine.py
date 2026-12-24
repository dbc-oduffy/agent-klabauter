"""coordinator_core.write_guards.engine — runner for the PreToolUse Write/Edit guards.

Discovers per-guard modules in this package (each exposing CLASS / MATCHERS /
PRIORITY / check(payload) per INTERFACE.md) and evaluates a PreToolUse payload:

  * hard-deny guards run first, in PRIORITY order (lower first); the first
    non-None return wins → that deny envelope is emitted, evaluation stops —
    UNLESS a one-shot operator unlock is on file for this
    ``(session_id, guard_name)`` pair (`coordinator_core.session.
    guard_unlock_sentinel`), in which case that guard's deny is skipped and
    the loop continues to the next hard-deny guard. An unresolvable
    session_id never grants — fail closed. Every hard-deny that IS emitted
    (unlock absent or session_id unresolvable) has the in-session unlock
    line appended to its `permissionDecisionReason` here, at this single
    seam, before it is returned — see `guard_unlock_sentinel.annotate_deny`
    (docs/plans/2026-08-03-in-session-operator-unlock-for-the-hard-.md § C4).
    A guard added tomorrow inherits the line for free; no per-guard edit.
  * if no hard-deny fired, advisory guards run in PRIORITY order. By default
    (`aggregate=False`, every existing call site) the FIRST non-None advisory
    wins (a PreToolUse response carries at most one envelope) and evaluation
    stops there — byte-identical to pre-C6 behaviour. An opt-in
    `aggregate=True` (docs/plans/2026-08-06-windows-hot-path-less-work-per-
    interpreter.md chunk C6) instead runs every applicable advisory and
    returns the full list of firing envelopes, in PRIORITY order; see
    `evaluate`'s own docstring for the full contract and the resulting
    change in `_record_advisory_fire` call arity.

Every guard's own failure is contained (a raising check is treated as no-op
ALLOW for advisories; hard guards that intend to fail-closed do so inside their
own check() by returning a deny — the engine never fabricates a deny on a guard
crash, matching the DoE dispatcher's per-check isolation).

Stateless / spawn-per-call (DR-215). stdin-based (no argv params) so it is not
exposed to the Windows ARG_MAX / fcntl regressions that affect argv/locked_rmw
paths.

Prior-question check (docs/plans/2026-08-22-the-import-path-costs-nothing.md
chunk C10): discovery itself does need to happen on every Write/Edit/MultiEdit
/NotebookEdit — a write cannot be evaluated without first knowing which guards
match its path/tool — so the question is not "should this run at all" but
"does it need to cost 53 imports to run". `_discover_guards()` below is
the answer: two-stage lazy import (static AST metadata scan, then a deferred
real import only for guards actually reached this call), not memoization —
see `evaluate()`'s own docstring for why those are orthogonal fixes.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import pkgutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from coordinator_core.bash_guards.leg_attribution import leg as _leg

_PHASES_MODULE = "coordinator_core.hooks._preuse_phases"


def _check_deadline(phase: str) -> None:
    """Raise `DeadlineStop(phase)` when a preuse dispatch is past its deadline. A no-op unless
    `hooks._preuse_phases` is already loaded: importing it here would drag the hooks package
    into the cold guard chain, and nothing could be bound without it."""
    mod = sys.modules.get(_PHASES_MODULE)
    if mod is not None and mod._HOOK_DEADLINE.get() is not None:
        mod.check_deadline(phase)


# The deny/advisory bookkeeping dependencies pull tempfile, subprocess and threading
# transitively; they load on first fire, not at import (import-budget ceiling).
# Module-level names stay patchable seams.


def _annotate_unlock(*args: Any, **kwargs: Any) -> Any:
    from coordinator_core.session.guard_unlock_sentinel import annotate_deny

    return annotate_deny(*args, **kwargs)


def _consume_unlock(*args: Any, **kwargs: Any) -> Any:
    from coordinator_core.session.guard_unlock_sentinel import consume

    return consume(*args, **kwargs)


def _override_keys_doc_display(*args: Any, **kwargs: Any) -> Any:
    from coordinator_core.bash_guards._helpers import resolve_override_keys_doc_display

    return resolve_override_keys_doc_display(*args, **kwargs)


def _record_advisory_fire(*args: Any, **kwargs: Any) -> Any:
    from coordinator_core.guard_advisory_counter import record_advisory_fire

    return record_advisory_fire(*args, **kwargs)


def _record_deny_fire(*args: Any, **kwargs: Any) -> Any:
    from coordinator_core.guard_advisory_counter import record_deny_fire

    return record_deny_fire(*args, **kwargs)


_PKG_NAME = __name__.rsplit(".", 1)[0]  # "coordinator_core.write_guards"
_PKG_DIR = str(Path(__file__).resolve().parent)

# NOTE (DR-054-adjacent, 2026-07-15): the subagent write-sandbox confinement
# (coordinator_core.subagent_sandbox) was removed from this engine — it
# surprised EMs and dispatched subagents by hard-denying legitimate writes
# outside a narrow sandbox. The `policy_path` param below is retained (accepted
# but unused) so the DoE dispatcher needs no change. Other write guards
# (illegal-filename, tracker-edit, consumed-handoff, etc.) are unaffected.

_VALID_CLASSES = {"hard-deny", "advisory"}
_VALID_MATCHERS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

#: Opt-in guards, by module name -> the environment variable that enables
#: each. Unless that variable is 1/true/on, hot-path discovery skips the module
#: before reading its source or importing it. `discover_guard_names()` still
#: lists them. Trap: `os.environ` is the caller's only because this engine runs
#: in the hook's own process; a pooled engine must thread the caller's env.
_ENV_GATED_GUARDS: Dict[str, str] = {
    "block_em_strict_dispatch_code_write": "COORDINATOR_STRICT_DISPATCH",
}
_ENV_FLAG_TRUE = frozenset({"1", "true", "on"})

#: trap: these join the winning advisory and are imported on every matching first-wins call.
_APPENDED_ADVISORIES = frozenset({"nudge_scratch_needed_file"})


class _Guard:
    __slots__ = ("name", "cls", "matchers", "priority", "check")

    def __init__(self, name: str, cls: str, matchers: List[str], priority: int,
                 check: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> None:
        self.name = name
        self.cls = cls
        self.matchers = matchers
        self.priority = priority
        self.check = check


def _parse_guard_literals(source: str) -> Optional[Dict[str, Any]]:
    """Shared source-string core, extracted so `_cheap_guard_metadata` (below)
    and `guard_class_relay.py` (docs/plans/2026-08-29-a-guard-class-flip-
    announces-itself.md chunk C1) read the SAME literal values off a guard
    module's source without a second parser.

    EXTRACTION BOUNDARY: this function parses a source string and returns the
    RAW literal values for `CLASS` / `MATCHERS` / `PRIORITY` (or `None` on
    unparseable or non-literal source) — it does no validation whatsoever.
    `_VALID_CLASSES` / `_VALID_MATCHERS` membership, the matchers-non-empty
    check, the int-`PRIORITY` check, and the both-`CLASS`-and-`MATCHERS`-found
    requirement all stay in `_cheap_guard_metadata`, which must keep returning
    `None` under exactly the same conditions it did before this extraction.

    Returns a dict with keys `cls`, `found_cls`, `matchers`, `found_matchers`,
    `priority` (default `100` when absent) — never `None` unless the source
    itself fails to parse or one of the three names is assigned a non-literal
    expression, matching the strictness `_cheap_guard_metadata` already had.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    result: Dict[str, Any] = {
        "cls": None,
        "found_cls": False,
        "matchers": None,
        "found_matchers": False,
        "priority": 100,
    }
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            continue
        target = node.targets[0].id
        if target not in ("CLASS", "MATCHERS", "PRIORITY"):
            continue
        try:
            value = ast.literal_eval(node.value)
        except Exception:
            return None
        if target == "CLASS":
            result["cls"], result["found_cls"] = value, True
        elif target == "MATCHERS":
            result["matchers"], result["found_matchers"] = value, True
        elif target == "PRIORITY":
            result["priority"] = value
    return result


_LITERALS_CACHE: Dict[str, Tuple[Tuple[int, int], Optional[Dict[str, Any]]]] = {}


def _cheap_guard_metadata(name: str) -> Optional[Tuple[str, List[str], int]]:
    """Stage ONE of the two-stage lazy import (reusing the shape already shipped
    by the DoE-side registry, 9 guards, and the Stop-family registry, 4 guards
    -- coordinator-content-repo repo's `coordinator/hooks/scripts/_guard_runner.py`'s
    `GuardScopeDescriptor` / `build_registry_entries`): read `CLASS`, `MATCHERS`,
    `PRIORITY` off the module's SOURCE via `ast.parse`, without importing it or
    any of its (often heavy, transitively-chained) dependencies.

    Every write_guards module declares these three names as bare top-level
    literal assignments (INTERFACE.md) — no expression evaluation, no executed
    imports, needed to read them. Returns `None` when the static scan cannot
    establish a confident literal value (missing name, non-literal expression,
    unparseable source) — the caller's job is to fall back to a real import for
    just that one module, correctness taking precedence over speed for the rare
    case a guard's metadata is not a plain literal.
    """
    path = Path(_PKG_DIR) / f"{name}.py"
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _LITERALS_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        parsed = cached[1]
    else:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        parsed = _parse_guard_literals(source)
        _LITERALS_CACHE[key] = (stamp, parsed)
    if parsed is None:
        return None
    if not (parsed["found_cls"] and parsed["found_matchers"]):
        return None
    cls_val = parsed["cls"]
    matchers_val = parsed["matchers"]
    priority_val = parsed["priority"]
    if cls_val not in _VALID_CLASSES:
        return None
    if not isinstance(matchers_val, (list, tuple)):
        return None
    matchers_val = [m for m in matchers_val if m in _VALID_MATCHERS]
    if not matchers_val:
        return None
    if not isinstance(priority_val, int):
        return None
    return cls_val, matchers_val, priority_val


def _make_lazy_check(
    name: str, import_failed: List[str]
) -> Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Stage TWO of the two-stage lazy import: the real `importlib.import_module`
    is deferred into this closure, reached only when the guard it belongs to is
    actually about to run its `check()` — i.e. only for guards up to and
    including whichever one decides the call (hard-deny) or fires first
    (advisory, non-aggregate). A guard past that point is never imported at all
    for this call.

    A raise on import is recorded into `import_failed` here, at invocation
    time, instead of upfront during discovery — the direct consequence of
    going lazy: a guard whose import would have failed but that this call
    never reached (short-circuited past) is not detected as failing THIS call.
    `discover_guard_names()` (full eager discovery, unchanged) remains the
    surface that always surfaces every import failure regardless of
    short-circuiting.
    """

    def _check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            mod = importlib.import_module(f"{_PKG_NAME}.{name}")
        except Exception:
            if name not in import_failed:
                import_failed.append(name)
            return None
        return mod.check(payload)

    return _check


def _discover_guards() -> Tuple[List[_Guard], List[str]]:
    """Hot-path discovery, called by `evaluate()` on every Write/Edit/MultiEdit
    /NotebookEdit — and the monkeypatch seam every existing `evaluate()` test
    uses to inject fake guards; keep this name stable. Builds the same
    `(guards, import_failed)` shape as `_discover_guards_full()` but never
    imports a guard module merely to learn its `CLASS`/`MATCHERS`/`PRIORITY`
    (`_cheap_guard_metadata`, stage one). The real import of a guard's body is
    deferred to `_make_lazy_check` (stage two) and only happens if
    `evaluate()` actually reaches that guard's `check()` this call.

    A module the static scan cannot confidently classify falls back to the
    original eager import for THAT module only — same filtering rules as
    `_discover_guards_full()` (broken/non-guard modules silently absent, a
    raise on import recorded into `import_failed`).
    """
    guards: List[_Guard] = []
    import_failed: List[str] = []
    for mod_info in pkgutil.iter_modules([_PKG_DIR]):
        name = mod_info.name
        if name in ("engine", "__main__") or name.startswith("_"):
            continue
        flag = _ENV_GATED_GUARDS.get(name)
        if flag and os.environ.get(flag, "").strip().lower() not in _ENV_FLAG_TRUE:
            continue
        meta = _cheap_guard_metadata(name)
        if meta is None:
            try:
                mod = importlib.import_module(f"{_PKG_NAME}.{name}")
            except Exception:
                import_failed.append(name)
                continue
            cls = getattr(mod, "CLASS", None)
            matchers = getattr(mod, "MATCHERS", None)
            check = getattr(mod, "check", None)
            priority = getattr(mod, "PRIORITY", 100)
            if cls not in _VALID_CLASSES or not callable(check):
                continue
            if not isinstance(matchers, (list, tuple)):
                continue
            matchers = [m for m in matchers if m in _VALID_MATCHERS]
            if not matchers:
                continue
            guards.append(_Guard(name, cls, list(matchers), int(priority), check))
            continue
        cls, matchers, priority = meta
        guards.append(
            _Guard(name, cls, matchers, priority, _make_lazy_check(name, import_failed))
        )
    return guards, import_failed


def _discover_guards_full() -> Tuple[List[_Guard], List[str]]:
    """Import every sibling module exposing the guard interface; skip the rest.

    Full-introspection path, used ONLY by `discover_guard_names()` (below) —
    never on the per-write hot path (that's `_discover_guards()`, the lazy
    one). Kept eager and complete on purpose: a caller wanting every import
    failure surfaced regardless of any evaluate()-style short-circuit (CI's
    `test_guard_registry_manifest.py`, an operator-visible signal) needs the
    unconditional full scan this function still performs.

    Returns `(guards, import_failed)`. `import_failed` names modules that
    RAISED on import — the anomaly this return exists to surface (see
    `discover_guard_names()` below). Modules that are intentionally not guards
    (`engine`, `__main__`, underscore-prefixed shared helpers) or that import
    cleanly but lack a valid CLASS/MATCHERS/check are NOT included in
    `import_failed` — those are by-design filtering, not a failure.
    """
    guards: List[_Guard] = []
    import_failed: List[str] = []
    for mod_info in pkgutil.iter_modules([_PKG_DIR]):
        name = mod_info.name
        if name in ("engine", "__main__") or name.startswith("_"):
            continue
        try:
            mod = importlib.import_module(f"{_PKG_NAME}.{name}")
        except Exception:
            # A broken guard module must never take the whole engine down —
            # it is simply absent (fail-open for that guard), matching the DoE
            # dispatcher's source-time isolation. Its name is still collected
            # so callers can surface the omission instead of it being silent.
            import_failed.append(name)
            continue
        cls = getattr(mod, "CLASS", None)
        matchers = getattr(mod, "MATCHERS", None)
        check = getattr(mod, "check", None)
        priority = getattr(mod, "PRIORITY", 100)
        if cls not in _VALID_CLASSES or not callable(check):
            continue
        if not isinstance(matchers, (list, tuple)):
            continue
        matchers = [m for m in matchers if m in _VALID_MATCHERS]
        if not matchers:
            continue
        guards.append(_Guard(name, cls, list(matchers), int(priority), check))
    return guards, import_failed


def discover_guard_names() -> Tuple[List[str], List[str]]:
    """Public, check()-free introspection: `(loaded_guard_names, import_failed_names)`.

    Runtime-visible half of the silent-omission fix (docs/plans/2026-07-29-
    hook-fan-in-write-path.md C12): a guard module that fails to import is no
    longer just absent — its name comes back in `import_failed` so a caller
    (the DoE PreToolUse dispatcher) can emit an operator-visible signal instead
    of the omission being silent. Pairs with
    `write_guards/tests/test_guard_registry_manifest.py`, the CI-visible half
    (a manifest mismatch fails a test instead of vanishing quietly) — that test
    only catches import failures reproducible in CI; an environment-dependent
    one (unresolvable agent-klabauter root, missing dependency, a Windows-only import
    quirk on one operator's machine) is exactly what this runtime signal is for.
    """
    guards, import_failed = _discover_guards_full()
    return [g.name for g in guards], import_failed


def _run_check(guard: _Guard, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    _check_deadline(guard.name)
    try:
        with _leg(guard.name):
            return guard.check(payload)
    except Exception:
        # Advisory crash → no-op. A hard guard that wants fail-closed encodes
        # that inside check() by returning a deny; the engine does not invent one.
        return None


def _apply_level(
    name: str, out: Dict[str, Any], session_id: str, cwd: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Resolve a hard-deny at the policy point (``apply_guard_level``).

    An envelope a guard already resolved at ``floor`` is returned unchanged: the
    guard judged the caller, and a second pass would demote a subagent's deny.

    Warn delivery is once per session when a gitdir and session id resolve;
    otherwise every occurrence warns.
    """
    from coordinator_core.machine_profile import LEVEL_RECORD_KEY, apply_guard_level

    if out.get(LEVEL_RECORD_KEY) == "floor":
        return out
    once = None
    if session_id:
        try:
            from coordinator_core.write_guards._repo_root import resolve_repo_root

            with _leg("apply_level.gitdir"):
                root = resolve_repo_root(cwd)
                gitdir = Path(root) / ".git" if root else None
                if gitdir is not None and gitdir.is_dir():
                    once = (gitdir, session_id)
        except Exception:
            once = None
    with _leg("apply_level.policy"):
        return apply_guard_level(name, out, once=once)


def _append_advisories(
    winner: Optional[Dict[str, Any]], guards: List[_Guard], payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """``winner`` with each appended guard's text on its own line BEFORE its ``additionalContext``,
    or that text alone when nothing won. A deny envelope is returned unchanged; never raises."""
    try:
        if winner is not None:
            from coordinator_core.machine_profile import is_deny_envelope

            if is_deny_envelope(winner):
                return winner
        texts: List[str] = []
        for g in guards:
            out = _run_check(g, payload)
            text = ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext")
            if not text:
                continue
            texts.append(text)
            try:
                _record_advisory_fire(g.name, payload.get("session_id") or "", payload.get("cwd"))
            except Exception:
                pass
        if not texts:
            return winner
        merged = dict(winner or {})
        hso = dict(merged.get("hookSpecificOutput") or {"hookEventName": "PreToolUse"})
        if hso.get("additionalContext"):
            texts.append(hso["additionalContext"])
        # invariant: appended text leads, so a cue word in the winner cannot strip it from the dedupe key.
        hso["additionalContext"] = "\n".join(texts)
        merged["hookSpecificOutput"] = hso
        return merged
    except Exception:
        # invariant: a deadline stop here must not cost the caller the winner already computed.
        return winner


def evaluate(
    payload: Dict[str, Any],
    *,
    policy_path: Optional[str] = None,
    cwd: Optional[str] = None,
    skipped_out: Optional[List[str]] = None,
    aggregate: bool = False,
    deny_only: bool = False,
) -> Optional[Dict[str, Any] | List[Dict[str, Any]]]:
    """Evaluate all guards; return the single hookSpecificOutput dict, or None (ALLOW).

    `deny_only` runs only guards with a registered deny class (`deny_registry.guard_deny_class`, subagent
    classes included for an `agent_id` payload) and skips the advisory phase: the cold host path for a
    worker write, whose advisories are dropped anyway and whose full chain overruns the host guard's wall.

    `skipped_out`, if given a list, is populated in-place with the names of
    guard modules that raised on import during THIS call's discovery pass —
    lets a caller (the DoE dispatcher) get the same signal
    `discover_guard_names()` would return without triggering a second,
    independent `_discover_guards()` pass (a duplicated directory-scan +
    import-probe over all guard modules) on every write.

    `_discover_guards()` runs fresh on every call within a process (no
    memoization here — see `docs/plans/2026-08-06-windows-hot-path-less-
    work-per-interpreter.md` chunk C5, deliberately `wont_do`); a repeat
    caller wanting to avoid re-discovery should memoize its own result. That
    question (memoizing a repeat caller's own result across TWO calls in one
    process) is orthogonal to the two-stage lazy-import fix in this chunk (not
    importing 53 modules' worth of transitive dependencies on the FIRST call):
    a cache only ever saves the second of at most two calls per process, but
    every hook invocation is a fresh process, so it never touches this cost —
    only not-importing does. `_discover_guards()` reads each guard
    module's `CLASS`/`MATCHERS`/`PRIORITY` via a static AST scan of its
    source (`_cheap_guard_metadata`), never importing the module itself; the
    real import (`_make_lazy_check`) is deferred until `evaluate()` actually
    reaches that guard's `check()` in PRIORITY order this call — a guard
    short-circuited past (a hard-deny fired before it, or the first-wins
    advisory already fired) is never imported at all. The two-stage shape
    mirrors what the DoE-side (9 guards) and Stop-family (4 guards) registries
    already ship.

    AGGREGATION (opt-in, `docs/plans/2026-08-06-windows-hot-path-less-work-
    per-interpreter.md` chunk C6): pass `aggregate=True` to get EVERY
    matching advisory back, in PRIORITY order, as a `List[Dict[str, Any]]`
    (empty list if none fired) instead of the legacy single-envelope
    shape. Every existing call site omits `aggregate` and keeps today's
    behaviour byte-identical: `Optional[Dict[str, Any]]`, the FIRST
    non-None advisory, evaluation stopping there. A keyword-only parameter
    sharing this one implementation was chosen over a sibling function so
    the hard-deny phase, discovery, and matcher-filtering logic have exactly
    one copy to keep in sync — a sibling function would either duplicate
    that phase or import back into this one for no benefit.

    The hard-deny phase is UNCHANGED by `aggregate` and still short-circuits
    before any advisory runs, in both shapes.

    Unlock/consume: `_consume_unlock` (see `coordinator_core.session.
    guard_unlock_sentinel`) is used ONLY by the hard-deny phase above, both
    before and after this change. Advisories have no unlock/consume path at
    all — nothing here invents one for the aggregate shape either.

    Per-guard bookkeeping (`_record_advisory_fire`) runs once per advisory
    RETURNED, in both shapes — under `aggregate=True` that means once per
    entry in the returned list, not once per call. This is a deliberate
    arity change from the pre-C6 counter (which fired at most once per
    `evaluate()` call, matching the old at-most-one-advisory contract); see
    `coordinator_core.guard_advisory_counter` for the record shape. The
    counter's own record does not carry an arity-distinguishing field (out
    of this chunk's write scope, `coordinator_core/write_guards/engine.py`
    only) — this docstring paragraph is the distinguishability note: a
    reader of `advisory-fire-counts.jsonl` should treat any session whose
    records were produced by a caller passing `aggregate=True` as
    potentially having more than one record per triggering `evaluate()`
    call, which is an arity change in the counter's calling convention, not
    a behavioural change in what counts as an advisory firing.
    """
    tool_name = payload.get("tool_name") or ""
    if tool_name not in _VALID_MATCHERS:
        return [] if aggregate else None

    with _leg("guard_discovery"):
        guards, import_failed = _discover_guards()
    if skipped_out is not None:
        skipped_out[:] = import_failed
    applicable = [g for g in guards if tool_name in g.matchers]
    if deny_only:
        from coordinator_core.deny_registry import guard_deny_class

        subagent = bool(payload.get("agent_id"))
        applicable = [g for g in applicable if guard_deny_class(g.name, subagent=subagent)]

    from coordinator_core import warp_live

    # Trap: a launch record or token a guard writes is not seen by a later guard of the same evaluation.
    with warp_live.listing_scope():
        return _guard_phases(applicable, payload, aggregate=aggregate, deny_only=deny_only)


def _guard_phases(
    applicable: List[_Guard], payload: Dict[str, Any], *, aggregate: bool, deny_only: bool
) -> Optional[Dict[str, Any] | List[Dict[str, Any]]]:
    """`evaluate`'s hard-deny then advisory phases over the already-filtered guards."""
    # --- hard-deny phase (first non-None wins), PRIORITY order ---------------
    hard = sorted(
        (g for g in applicable if g.cls == "hard-deny"),
        key=lambda g: g.priority,
    )
    held: Optional[Dict[str, Any]] = None
    for g in hard:
        out = _run_check(g, payload)
        if out is not None:
            session_id = payload.get("session_id") or ""
            out = _apply_level(g.name, out, session_id, payload.get("cwd"))
            if out is None:
                continue
            from coordinator_core.machine_profile import is_deny_envelope

            if not is_deny_envelope(out):
                try:
                    _record_advisory_fire(g.name, session_id, payload.get("cwd"))
                except Exception:
                    pass
                if held is None:
                    held = out
                continue
            if session_id and _consume_unlock(session_id, g.name):
                try:
                    _record_deny_fire(g.name, session_id, True, payload.get("cwd"))
                except Exception:
                    pass
                continue
            try:
                _record_deny_fire(g.name, session_id, False, payload.get("cwd"))
            except Exception:
                pass
            agent_id = payload.get("agent_id") or ""
            return _annotate_unlock(
                out,
                session_id,
                g.name,
                _override_keys_doc_display(),
                agent_id=agent_id,
                payload=payload,
            )

    # --- advisory phase, PRIORITY order ---------------------------------------
    # Legacy shape (aggregate=False): first non-None wins, at most one.
    # Aggregate shape (aggregate=True): every non-None advisory is collected
    # and returned, still in PRIORITY order.
    if deny_only:
        return [] if aggregate else None
    advisories = sorted(
        (g for g in applicable if g.cls == "advisory"),
        key=lambda g: g.priority,
    )
    appended: List[_Guard] = []
    if not aggregate:
        appended = [g for g in advisories if g.name in _APPENDED_ADVISORIES]
        advisories = [g for g in advisories if g.name not in _APPENDED_ADVISORIES]
    if held is not None and not aggregate:
        # A demoted hard-deny advisory must not shadow an advisory-class guard
        # that returns a deny envelope (guard_doctrine_surface_edits floor deny).
        from coordinator_core.machine_profile import is_deny_envelope

        for g in advisories:
            out = _run_check(g, payload)
            if out is not None and is_deny_envelope(out):
                try:
                    _record_advisory_fire(g.name, payload.get("session_id") or "", payload.get("cwd"))
                except Exception:
                    pass
                return out
        return _append_advisories(held, appended, payload)
    if aggregate:
        fired: List[Dict[str, Any]] = [held] if held is not None else []
        for g in advisories:
            out = _run_check(g, payload)
            if out is not None:
                try:
                    _record_advisory_fire(g.name, payload.get("session_id") or "", payload.get("cwd"))
                except Exception:
                    pass
                fired.append(out)
        return fired

    for g in advisories:
        out = _run_check(g, payload)
        if out is not None:
            try:
                _record_advisory_fire(g.name, payload.get("session_id") or "", payload.get("cwd"))
            except Exception:
                pass
            return _append_advisories(out, appended, payload)

    return _append_advisories(None, appended, payload)


def evaluate_payload_json(
    payload_text: str,
    *,
    policy_path: Optional[str] = None,
    cwd: Optional[str] = None,
    skipped_out: Optional[List[str]] = None,
    aggregate: bool = False,
) -> Optional[Dict[str, Any] | List[Dict[str, Any]]]:
    """Parse a PreToolUse JSON payload string and evaluate. Unparseable → ALLOW (None).

    `aggregate` is forwarded verbatim to `evaluate()`; see its docstring for the
    two return shapes. Default `False` keeps every existing caller
    byte-identical: the FIRST matching advisory, evaluation stopping there.

    Why this parameter exists here at all, and why its ABSENCE was dangerous.
    This is the entry point the out-of-repo PreToolUse dispatchers call — they
    have no access to `evaluate()`. Until 2026-08-21 the keyword stopped at
    `evaluate()`, so a caller doing the obvious thing
    (`evaluate_payload_json(raw, aggregate=True)`) got `TypeError: unexpected
    keyword argument`. In a dispatcher that wraps this call in a fail-open
    `except Exception`, that TypeError disables EVERY guard for that event --
    hard-denies included -- and the result is indistinguishable from a clean
    allow. A silent total-bypass, triggered by a caller asking for MORE
    checking. Caught in review by coordinator-content-repo-em before it shipped.

    negative-spec -- if a future signature change makes this delegate to a
    callee with different keywords, forward them explicitly like this rather
    than leaving a caller to discover the gap through a swallowed TypeError.
    A parameter that exists on the inner function and not on the seam callers
    actually reach is a trap, not an encapsulation.
    """
    try:
        payload = json.loads(payload_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    # D4 (docs/plans/2026-09-11-state-writers-claim-through-one-seam.md § C6):
    # this is the one entry both `__main__.main()` and the out-of-repo
    # PreToolUse dispatchers converge on -- wrapped ONCE here, never per
    # guard site, so a to-fix guard's seam-routed write (e.g.
    # `validate_frontmatter_schema_deny._capture_guard_forensics`) lands a
    # claim under whichever caller invoked this function. Deferred import:
    # a payload that trips no seam-routed guard write still pays no import
    # cost beyond this module's own.
    from coordinator_core.cli_entry import recording_declared_writes  # noqa: PLC0415 -- deferred, see comment

    with recording_declared_writes(cwd=cwd):
        return evaluate(
            payload,
            policy_path=policy_path,
            cwd=cwd,
            skipped_out=skipped_out,
            aggregate=aggregate,
        )
