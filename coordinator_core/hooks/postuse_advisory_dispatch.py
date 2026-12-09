"""
coordinator_core.hooks.postuse_advisory_dispatch — PostToolUse advisory dispatcher op.

Purpose: Folds five PostToolUse advisory checks — context-pressure, runtime-tripwire,
a one-time first-Agent-dispatch sidecar advisory, the unauthorized-handoff nudge, and
the Group EM watch arming advisory — plus two silent bookkeeping legs (a Workflow-run
capture, and a Bash-commit claim-release), into a single in-process op, eliminating
bash.exe spawns per tool call on Windows.
Context-pressure, runtime-tripwire, and the Group EM watch arming check fire on ALL
PostToolUse events (no tool_name gate — all three are universal, cheap to
short-circuit); the first-Agent-dispatch advisory fires only on tool_name == "Agent",
and only once per session; the unauthorized-handoff nudge only on tool_name == "Write"
with a handoff/spinoff file_path. The latter two narrow themselves internally — no
handler-level tool_name gate is applied to the universal three. The Workflow-run
capture (`_capture_workflow_run_record_sync`) narrows itself the same way, on
tool_name == "Workflow", but never contributes advisory text — see its own docstring.
The Bash-commit claim-release leg (`_release_claims_on_bash_commit_sync`, R03 of
docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-fyi-rest.md) narrows itself on
tool_name == "Bash" plus a `git commit -- <paths>` match, also never contributing
advisory text — see its own docstring. DORMANT IN PRODUCTION TODAY (traced
2026-09-26, review-integration on this row): coordinator-content-repo's dispatcher stub
(coordinator/hooks/scripts/postuse-advisory-dispatch.py) never maps
`tool_input.command` into params for any tool_name, and coordinator-content-repo's
hooks.json matcher for this dispatcher does not include `Bash` at all
(`Write|Edit|MultiEdit|NotebookEdit|Agent|Workflow`) — so the hook process
is never invoked on a Bash PostToolUse event, and even if it were, `command`
would arrive as "". Both are coordinator-content-repo-side wiring fixes, outside this
engine repo; see test_real_doe_wrapper_shape_never_forwards_command_for_bash
in test_postuse_bash_commit_releases_claims.py.

There used to be a sixth advisory here, `_check_workflow_monitor_arm_sync`, naming an
exact `Monitor(...)` call for the EM to paste against a just-launched background
Workflow run. Retired per docs/plans/2026-09-26-coordinator-remedies-engine-items.md
(C3, R2): the watcher (coordinator_core.workflow_watch) no longer needs a per-event
Monitor invitation — it defaults to rendering exactly one terminal line and exits, so
there is nothing left to watch live unless the EM explicitly asks for it (`--follow`).
The one piece of that leg still load-bearing — persisting `{run_id, scriptPath, args}`
so a later PreCompact can carry the resume call across a compaction that killed the
run's own session state (coordinator_core.hooks.context_pressure_precompact reads
these records) — survives as the silent capture leg above.

The session-scoped checks run concurrently via asyncio.gather. Whichever fire have
their additionalContext texts merged with a blank-line separator into ONE
post_advisory() call (a PostToolUse hook must emit at most one JSON object). When none
fire, no_advisory() is returned.

Port of: postuse-advisory-dispatch.sh (DoE 2f8b8450, 2026-07-16). The first-Agent-
dispatch sidecar advisory and the Group EM watch arming advisory have no bash-era
equivalent — added directly here. The unauthorized-handoff nudge is a fan-in of DoE's
separate PostToolUse(Write) registration, whose logic already lived in this engine
(coordinator_core.hooks.nudge_unauthorized_handoff, still registered as its own op for
direct callers) — folding it here drops Write's registration count by one.

Translation notes:
    check_context_pressure      → _check_context_pressure_sync (session_id + transcript_path)
    check_runtime_tripwire      → _check_runtime_tripwire_sync (session_id + agent_id)
    (new) first-Agent-dispatch  → _check_first_agent_dispatch_sync (session_id + tool_name)
    (fan-in) unauthorized-handoff → nudge_unauthorized_handoff.advisory_text
                                    (tool_name + file_path + content + transcript_path)
    (new) hand-written-plan     → nudge_hand_written_plan.advisory_text (Write to docs/plans/
                                    without plan_id; names artifact.adopt; merges after the
                                    unauthorized-handoff text)
    (new) group-em-watch-arm    → _check_group_em_watch_arm_sync
                                    (session_id + transcript_path)
    (new) workflow-run capture  → _capture_workflow_run_record_sync (bookkeeping only,
                                    no advisory text)
                                    (session_id + transcript_path + tool_name)
    jq merge logic               → plain string concatenation + post_advisory()
    The five advisory-emitting checks return str advisory text or "" — "" means
    "did not fire". The capture leg returns nothing and is never merged.

Spec backlink: pln-pcore-04-advisory-hook-ops-mak-b219a8 § C7,
docs/plans/2026-08-31-the-group-em-tick-carries-standing-obligations.md § C10
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.ipc import register_op
from coordinator_core.hooks._envelope import no_advisory, payload_of, post_advisory
from coordinator_core.hooks._payload import field
from coordinator_core.hooks import nudge_hand_written_plan, nudge_unauthorized_handoff
from coordinator_core.session.autonomous_sentinel import sentinel_path, sentinel_read_path
from coordinator_core.session.context_usage_sidecar import read_usage
from coordinator_core.session.mode_resolution import resolve_mode
from coordinator_core.session_hub_path import hub_for_common, session_dir_for
from coordinator_core.temp_layout import legacy_top_level_path, managed_tempdir

# `sentinel_path` is read directly by the mise-en-place CONTINUANCE detection
# below: `resolve_mode("autonomous", ...)` answers presence only, not the
# sentinel's `mode` field that separates autonomous from mise-en-place runs.


def _tempfile():
    """Function-local accessor for the `tempfile` module.

    Used from 5 functions in this module (advisory state I/O, the Sonnet-
    generation monitor, and the three PostToolUse checks) — a shared
    accessor avoids repeating `import tempfile` at every call site while
    keeping the module import out of eager module-load cost.

    Deliberately does NOT memoize the module reference into a module-level
    variable, unlike `ipc.py`'s/`lifecycle.py`'s `_log()`: `sys.modules`
    already caches the real `tempfile` import, so a repeated `import
    tempfile` here is a cheap dict lookup, not a re-import. `_log()`
    memoizes because `logging.getLogger(__name__)` does real construction
    work beyond the module lookup on every call — a cost this accessor
    doesn't have. Review: code-reviewer (P3 nit).
    """
    import tempfile
    return tempfile


#: Characters with no single form that both cmd.exe and a POSIX shell read
#: literally. `$` and backtick still expand INSIDE POSIX double quotes; a double
#: quote closes the quoting in both; a newline ends the command outright.
_ARG_UNSAFE_CHARS = '"$`\n\r'


def _portable_arg(value: str) -> str | None:
    """One argument that BOTH cmd.exe and a POSIX shell tokenize identically,
    or None when no such form exists for this value.

    `shlex.quote` was wrong here. It emits POSIX single-quote syntax, which is
    meaningful only to a POSIX shell -- on a Windows-first repo that is a
    POSIX-only primitive, and it worked only because the harness happened to
    pipe this command through bash on the one box it was measured on. An
    undocumented harness detail is not a portability argument.

    The portable form is a double-quoted path with FORWARD slashes:
      - cmd.exe honours double quotes, and normalisation leaves it no
        backslash to treat as an escape.
      - A POSIX shell honours double quotes and never sees a backslash to eat,
        which was the original corruption (a Windows path arriving as C:Users).
      - Windows path APIs and Python's os module both accept forward slashes,
        so the receiving watcher is unaffected.

    Returns None for a value carrying a character that cannot be made safe in
    both shells at once. The caller then emits NOTHING. A silent advisory is
    recoverable; a subtly wrong command line that aims a watcher at the wrong
    path is not, and neither is one that lets a filename interpolate a shell
    expression.
    """
    normalized = str(value).replace('\\', '/')
    if any(ch in normalized for ch in _ARG_UNSAFE_CHARS):
        return None
    return '"' + normalized + '"'

#: Generator-provenance declaration: every durable-state write in this
#: module (advisory-hook-state-<sid>.json, rt-bark-once-<sid>,
#: first-agent-dispatch-advisory-<sid>) lands under the fleet managed Temp root —
#: never a tracked repo artifact.
GENERATES: list = []

# ---------------------------------------------------------------------------
# Auto-compact threshold — derived at runtime, never a fixed ceiling.
#
# Auto-compaction fires at `window - 33,000` tokens (confirmed against the
# shipped binary, v2.1.278, and independently against Anthropic's published
# ~967K default on the 1M tier: 1,000,000 - 33,000 = 967,000). `window` is
# `CLAUDE_CODE_AUTO_COMPACT_WINDOW` where set — it outranks `/autocompact`,
# `--autocompact`, and the `autoCompactWindow` setting, confirmed empirically
# — else the model's own window, and an override above the model's window is
# clamped down to it rather than trusted past model capacity.
#
# The bands below compare raw token runway to this threshold, never a
# percentage of whichever window a given venue happens to report: the same
# cut reads as a low-40s percentage against an attended host's window and a
# low-90s percentage against a cloud client's, so a percentage band cannot
# travel between venues.
# ---------------------------------------------------------------------------
#: `min(maxOutputTokens, 20000) + 13000`, and `maxOutputTokens` has not been
#: observed below 20,000 on any tier this runs on.
_AUTO_COMPACT_RESERVE_TOKENS = 33_000

# The two band distances -- runway in tokens BACK from the threshold, not
# percentages of a window. This is the one genuinely open design value left
# in this derivation; both figures are runway budgets against the act each
# band asks for, not a port of the old 40/43 pair:
#   - ORANGE needs enough runway to let a session reach a natural stopping
#     point before checkpointing -- a phase boundary, not "wherever the tool
#     call happened to land". 100,000 tokens carries that.
#   - RED needs enough runway to bring the task spine current (TaskUpdate the
#     in-flight rows, record tried_and_abandoned) and commit -- a bounded,
#     mechanical act, not open-ended work. 70,000 tokens is the narrowest
#     width this same mechanism was ever observed to survive on: the band
#     sat at a 50,000-token runway (45% of a 1M window) on 2026-08-30 and
#     auto-compaction was observed landing before the act finished; 70,000
#     tokens (43% of that window) was not.
_ORANGE_RUNWAY_TOKENS = 100_000
_RED_RUNWAY_TOKENS = 70_000


def _model_window_tokens(context_window_block: Any) -> Optional[int]:
    """Return the model's own context window in tokens, or None when the
    reading does not name one.

    None, never a default. A transcript-fallback reading knows raw token
    counts but not the window they are a fraction of, and assuming the
    largest tier there computes both bands against a threshold that can be
    several times too generous -- the advisory then under-fires on exactly
    the venue the fallback exists to serve. An unknown window is resolved by
    the environment or it is no reading; this module's standing rule is that
    an unmeasured session is silent, never warned with a guessed number.
    """
    size = (
        context_window_block.get("context_window_size")
        if isinstance(context_window_block, dict)
        else None
    )
    if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
        return None
    return int(size)


def _canonical_model(model: object) -> str:
    """The model id without a `[1m]`-style suffix or a trailing `-YYYYMMDD` / `@YYYYMMDD` date."""
    text = re.sub(r"\[[^\]]*\]$", "", str(model or "").strip().lower())
    return re.sub(r"[@-]\d{8}(-v\d+:\d+)?$", "", text)


def _settings_window_override(
    model: str, model_window_tokens: Optional[int], source: Mapping[str, str]
) -> Optional[int]:
    """The user settings' compaction window for `model`: `modelSettings[model].autoCompactWindow`
    (`"auto"` is the model window), else the top-level `autoCompactWindow`; None when unset or
    unreadable. The settings file is `$CLAUDE_CONFIG_DIR/settings.json`, else `~/.claude`."""
    config_dir = source.get("CLAUDE_CONFIG_DIR")
    path = (Path(config_dir) if config_dir else Path.home() / ".claude") / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(settings, dict):
        return None
    block = settings.get("modelSettings")
    key = _canonical_model(model)
    value: object = None
    if isinstance(block, dict) and key:
        for name, entry in block.items():
            if isinstance(entry, dict) and _canonical_model(name) == key and "autoCompactWindow" in entry:
                value = entry["autoCompactWindow"]
                break
    if value is None:
        value = settings.get("autoCompactWindow")
    if isinstance(value, str) and value.strip().lower() == "auto":
        return model_window_tokens
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


_MIN_OBSERVED_PCT = 10.0
_OBSERVED_WINDOW_SLACK = 0.9


def _observed_window(context_window_block: Any, model_window_tokens: Optional[int]) -> Optional[float]:
    """The window the harness's `used_percentage` is measured against, recovered as
    live `current_usage` tokens / percentage; None unless the percentage is at least 10,
    the tokens are present and the implied window sits clearly below the model window.
    Mirrors `compaction_defaults.observed_window`."""
    if not isinstance(context_window_block, dict) or not model_window_tokens:
        return None
    pct = context_window_block.get("used_percentage")
    usage = context_window_block.get("current_usage")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct):
        return None
    if pct < _MIN_OBSERVED_PCT or not isinstance(usage, dict):
        return None
    tokens = sum(
        p
        for p in (
            usage.get(k)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        if not isinstance(p, bool) and isinstance(p, (int, float)) and math.isfinite(p) and p > 0
    )
    if tokens <= 0:
        return None
    implied = tokens * 100.0 / pct
    return implied if implied < model_window_tokens * _OBSERVED_WINDOW_SLACK else None


def _effective_auto_compact_window(
    model_window_tokens: Optional[int],
    env: Optional[Mapping[str, str]],
    model: Optional[str] = None,
    observed: Optional[float] = None,
) -> Optional[int]:
    """Resolve the window auto-compaction actually cuts against, or None when
    neither the reading nor the environment names one.

    `CLAUDE_CODE_AUTO_COMPACT_WINDOW` where set (outranks the harness's other
    override surfaces, confirmed empirically), else -- when the reading names a
    `model` -- the user settings' per-model or top-level `autoCompactWindow`,
    else `model_window_tokens`.
    An override larger than the model's own window is clamped down to it --
    the harness cannot compact against more context than the model has -- but
    an override with no model window to clamp against still resolves: it is
    the harness's own figure, and it is the one a cloud session has.
    """
    source = env if env is not None else os.environ
    raw = source.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    override: Optional[int] = None
    if raw:
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            parsed = 0
        if parsed > 0:
            override = parsed
    if override is None and model:
        override = _settings_window_override(model, model_window_tokens, source)
    if observed is not None and model_window_tokens and observed < model_window_tokens and (
        override is None or override >= model_window_tokens
    ):
        return int(observed)
    if override is None:
        return model_window_tokens
    if model_window_tokens is None:
        return override
    return min(override, model_window_tokens)


def _auto_compact_threshold_tokens(
    model_window_tokens: Optional[int],
    env: Optional[Mapping[str, str]],
    model: Optional[str] = None,
    observed: Optional[float] = None,
) -> Optional[int]:
    """The session's own resolved auto-compact cut in tokens, or None when no
    window resolves.

    Takes the already-resolved model window rather than re-deriving it from
    the reading: the caller needs the same figure to denominate `used_tokens`
    against, and two derivations of one number are two things to disagree.
    """
    effective_window = _effective_auto_compact_window(model_window_tokens, env, model, observed)
    if effective_window is None:
        return None
    return effective_window - _AUTO_COMPACT_RESERVE_TOKENS


def _used_tokens_and_display_pct(
    context_window_block: Any, denominator_tokens: Optional[int]
) -> tuple[Optional[float], Optional[int]]:
    """Return (used_tokens, display_pct), or (None, None) on no usable
    reading.

    Prefers the live token count from `current_usage` (input + cache creation
    + cache read). Else the harness's own `used_percentage` (sidecar path),
    converted against `denominator_tokens`, which is the auto-compact window
    the harness measures that percentage against -- never `context_window_size`.
    Falls back to `total_input_tokens` (transcript-fallback path), deriving a
    display percentage from the same denominator for message-text parity.

    `denominator_tokens` is the window the threshold itself was computed
    against. None means no window resolved at all, which is no reading -- the
    percentage arm would otherwise report a token count against nothing.
    """
    if denominator_tokens is None or denominator_tokens <= 0:
        return None, None
    if not isinstance(context_window_block, dict):
        return None, None

    usage = context_window_block.get("current_usage")
    if isinstance(usage, dict):
        parts = [
            usage.get(key)
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        ]
        parts = [
            p
            for p in parts
            if not isinstance(p, bool)
            and isinstance(p, (int, float))
            and math.isfinite(p)
            and p > 0
        ]
        if parts:
            live_tokens = float(sum(parts))
            return live_tokens, round(live_tokens / denominator_tokens * 100)

    used_percentage = context_window_block.get("used_percentage")
    if (
        not isinstance(used_percentage, bool)
        and isinstance(used_percentage, (int, float))
        and math.isfinite(used_percentage)
        and used_percentage >= 0
    ):
        used_tokens = used_percentage / 100.0 * denominator_tokens
        return used_tokens, round(used_percentage)

    total_input_tokens = context_window_block.get("total_input_tokens")
    if (
        not isinstance(total_input_tokens, bool)
        and isinstance(total_input_tokens, (int, float))
        and math.isfinite(total_input_tokens)
        and total_input_tokens >= 0
    ):
        display_pct = round(total_input_tokens / denominator_tokens * 100)
        return float(total_input_tokens), display_pct

    return None, None

# ---------------------------------------------------------------------------
# Durable per-session advisory state (file-backed).
#
# Regression note (fixed here): B-F1 re-plumbed these guards from /tmp sentinel
# files to in-memory module-level structures so this op stayed COMPUTE_ONLY
# (opened no file for write). That missed a load-bearing fact: this op is
# dispatched via a FRESH process per PostToolUse fire (DR-215 retired the
# resident daemon — coordinator_core/ipc.py:6-9,232-235). In-memory state
# never survives past the single call that created it, so every guard
# re-initialized empty on every fire and NONE of throttle / bark-once / dedup
# ever suppressed anything. Most visible as "COMPACTION OCCURRED" re-firing on
# every subsequent PostToolUse call for the rest of the session, because the
# sentinel file was no longer deleted (see the Phase 1 block below) and the
# in-memory consumption marker never persisted.
#
# Fix: persist state to a JSON sidecar in tempdir, keyed by session_id — same
# tempdir + session_id convention already used by the PreCompact sentinel this
# op reads (compaction-occurred-{session_id} / compaction-state-{session_id}.md,
# written by hooks.context_pressure_precompact). Writing this file makes the op
# MUTATING per DR-208 § 2 ("ambiguous cases — cache writes, lock files, temp
# files, advisory markers — classify MUTATING and fail-closed"); reclassified
# accordingly in coordinator_core/authz/classification.py. DR-208's
# single-writer-queue cost for MUTATING ops is an HTTP-exposure-time concern
# only (op_scopes.py: "HTTP/UDS gating vacated by DR-215 ... MUTATING ops are
# serial-by-construction in the in-process model") — there is no HTTP surface
# today, so this reclassification carries no runtime cost on the hot
# PostToolUse path this whole op exists to keep spawn-free.
#
# Concurrency note: writes are tmp-file + os.replace (atomic rename), so a
# reader never observes a partially-written file. Two near-simultaneous hook
# fires can still race a read-modify-write (last writer wins) — for a soft
# advisory signal this means "may fire twice instead of once" in the rare
# race window, never corruption. Deliberately no flock-based locking (Windows
# portability cost) for what remains a soft, best-effort signal.
#
# Disjoint files, not one shared file: context-pressure state
# (throttle/advisory/critical) and the runtime-tripwire bark-once sentinel are
# read/written by two different functions that run CONCURRENTLY within the
# same process via asyncio.gather + asyncio.to_thread (see the op handler
# below) — sharing one file across them would race a lost update between the
# two threads' independent load/mutate/save cycles.
# ---------------------------------------------------------------------------


def _managed_tmpdir() -> str:
    """Fleet-rooted managed Temp dir holding every session-keyed file this module writes."""
    return str(managed_tempdir())


def _dual_read_path(path: str) -> str:
    """`path` when it exists, else its pre-managed-layout top-level twin when that exists,
    else `path`: a session that began before the move keeps its state."""
    if os.path.exists(path):
        return path
    legacy = str(legacy_top_level_path(os.path.basename(path)))
    return legacy if os.path.exists(legacy) else path


def _advisory_state_path(tmpdir: str, session_id: str) -> str:
    return os.path.join(tmpdir, f"advisory-hook-state-{session_id}.json")


def _load_advisory_state(tmpdir: str, session_id: str) -> dict:
    """Read durable per-session context-pressure state.

    Never raises — missing/corrupt state degrades to an empty dict, which
    re-arms every guard. That is the fail-open direction: an advisory may
    re-fire once, but never gets stuck permanently suppressed by a corrupt
    state file.
    """
    try:
        from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object

        return bounded_json_object(_dual_read_path(_advisory_state_path(tmpdir, session_id))) or {}
    except Exception:
        return {}


def _save_advisory_state(tmpdir: str, session_id: str, state: dict) -> None:
    """Atomically persist durable per-session context-pressure state.

    Never raises — a failed write degrades to state loss (next call re-arms
    the guards it couldn't persist), not a crash.
    """
    path = _advisory_state_path(tmpdir, session_id)
    try:
        fd, tmp_path = _tempfile().mkstemp(dir=tmpdir, prefix=".advisory-hook-state-", suffix=".tmp")
    except Exception:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(state, fh)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _mark_advisory_fired(state: dict, transcript_hash: str, *, critical: bool) -> None:
    """Record a bark-once firing in `state` (mutated in place).

    A critical firing also counts as an advisory firing (mirrors the original
    _ADVISORY_FIRED.add() + _CRITICAL_FIRED.add() pairing) so a session that
    jumps straight past the advisory threshold to critical doesn't then also
    emit the advisory text on a later call for the same transcript_hash.
    """
    fired = state.setdefault("advisory_fired", [])
    if transcript_hash not in fired:
        fired.append(transcript_hash)
    if critical:
        cfired = state.setdefault("critical_fired", [])
        if transcript_hash not in cfired:
            cfired.append(transcript_hash)


# ---------------------------------------------------------------------------
# resolve_subagent_identity (pure function — mirrors coordinator-session.sh)
# ---------------------------------------------------------------------------


def _resolve_subagent_identity(agent_id: str, session_id: str) -> str:
    """Translate a subagent-side agent_id to the canonical EM-side id.

    Three paths (mirrors coordinator-session.sh resolve_subagent_identity):
        (a) Bare hex  ^[a-f0-9]{12,}$  — unnamed agent fast path; return unchanged.
        (b) Named teammate  ^a(.+)-[a-f0-9]{16}$  — build "<name>@session-<short8>".
        (c) Anything else → "" (fail-closed).

    Pure function — no filesystem I/O, no side effects.
    """
    if re.match(r"^[a-f0-9]{12,}$", agent_id):
        return agent_id

    m = re.match(r"^a(.+)-[a-f0-9]{16}$", agent_id)
    if m:
        name = m.group(1)
        if len(session_id) < 8:
            return ""
        short = session_id[:8]
        return f"{name}@session-{short}"

    return ""


# ---------------------------------------------------------------------------
# runtime_threshold_minutes (mirrors lib/runtime-thresholds.sh)
# ---------------------------------------------------------------------------


def _runtime_threshold_minutes(model: str) -> int:
    """Return runtime threshold minutes for a given model ID.

    Mirrors runtime-thresholds.sh runtime_threshold_minutes():
        [1m]/  -1m variants → RUNTIME_TRIPWIRE_OPUS_MIN   (default 25)
        *opus*              → RUNTIME_TRIPWIRE_OPUS_MIN   (default 25)
        *sonnet*            → RUNTIME_TRIPWIRE_SONNET_MIN (default 12)
        *haiku*             → RUNTIME_TRIPWIRE_HAIKU_MIN  (default 10)
        unknown / empty     → RUNTIME_TRIPWIRE_OPUS_MIN   (default 25)

    Env-var overrides are honoured (same names as the bash originals).
    """
    if "[1m]" in model or "-1m" in model:
        return int(os.environ.get("RUNTIME_TRIPWIRE_OPUS_MIN", "25"))
    if "opus" in model:
        return int(os.environ.get("RUNTIME_TRIPWIRE_OPUS_MIN", "25"))
    if "sonnet" in model:
        return int(os.environ.get("RUNTIME_TRIPWIRE_SONNET_MIN", "12"))
    if "haiku" in model:
        return int(os.environ.get("RUNTIME_TRIPWIRE_HAIKU_MIN", "10"))
    return int(os.environ.get("RUNTIME_TRIPWIRE_OPUS_MIN", "25"))


# ---------------------------------------------------------------------------
# _check_context_pressure_sync
# (mirrors context-pressure-advisory.sh check_context_pressure)
# ---------------------------------------------------------------------------


def _check_context_pressure_sync(
    session_id: str,
    transcript_path: str,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Blocking context-pressure advisory check.

    Returns non-empty advisory text when a threshold fires; "" otherwise.
    Never raises — fail-open on all I/O errors.

    Phase 1: Post-compaction sentinel bridge.
        /tmp/compaction-occurred-{session_id}  — sentinel written by PreCompact hook.
        /tmp/compaction-state-{session_id}.md  — session state snapshot.
        Consumption is delete-on-read (os.unlink) — the once-only firing guard
        for a SPECIFIC compaction event, not a per-session eternal flag; a long
        session can compact more than once, and each PreCompact fire rewrites a
        fresh sentinel that must be picked up again. False-positive guard: if
        transcript hasn't shrunk >=15% since PreCompact fired, treat as a false
        alarm and consume silently.

    Phase 2: Throttled (5 min) threshold warnings, sidecar-sourced (with a
    transcript fallback -- see below).
        Two bands and only two, both token-runway distances back from the
        session's own resolved auto-compact threshold (see
        `_auto_compact_threshold_tokens`): ORANGE (consider a handoff if the
        work cannot close within `_ORANGE_RUNWAY_TOKENS` more) and RED
        (commit and checkpoint now, ahead of compaction, with `_RED_RUNWAY_TOKENS` runway
        to bring the task spine current and commit). Nothing fires short of
        the orange bound, and a session with no usable reading gets silence,
        not an escalating UNKNOWN notice.

        The reading comes from
        `coordinator_core.session.context_usage_sidecar.read_usage` — the
        registered statusline is that sidecar's sole writer for the primary
        path; where no statusline runs (a cloud session registers none),
        `read_usage`'s own transcript-path fallback derives the same reading
        from the session's transcript JSONL.
        Self-throttle + bark-once guards persisted to a durable per-session JSON
        state file (_load_advisory_state / _save_advisory_state) — survives the
        fresh-process-per-fire execution model (see the module-level state-
        management comment above _advisory_state_path). Bark-once guards keyed
        by a hash of transcript_path (stable for the life of a session — this
        never opens the transcript).

    `env` is the CALLER's environment, threaded to the `resolve_mode` read
    rather than left to an ambient `os.environ` read inside them. `None` means
    "this caller carries none", which resolves ambiently — correct on the two
    legs where ambient IS the caller's environment (the cold fresh-process
    fire; the warm `isolated=True` leg, whose declared env set is mirrored into
    `os.environ` for the request's life) and the standing gap on the warm
    `isolated=False` degrade leg, where it is the daemon's. No production
    caller carries one today: the per-call `payload["env"]` this hook's
    handler could reach is `warm.hook_http.forwardable_env`'s guard-diet
    subset, which by construction cannot carry `CLAUDE_CODE_REMOTE` — handing
    it over would swap a rung-0 certainty for a rung-1 inference and read as a
    venue answer while being a truncated one.
    """
    if not session_id:
        return ""

    tmpdir = _managed_tmpdir()

    # -----------------------------------------------------------------------
    # Phase 1: Post-compaction sentinel bridge
    # -----------------------------------------------------------------------
    compaction_sentinel = _dual_read_path(os.path.join(tmpdir, f"compaction-occurred-{session_id}"))
    compaction_state = _dual_read_path(os.path.join(tmpdir, f"compaction-state-{session_id}.md"))

    if os.path.isfile(compaction_sentinel):
        # Consume-by-delete (restored — B-F1 had replaced this with an
        # in-memory-only marker to keep this op COMPUTE_ONLY; that marker never
        # survived the fresh-process-per-fire model, so the advisory re-fired on
        # every subsequent call. Deleting the sentinel is the once-only firing
        # guard for THIS compaction event specifically — a per-session eternal
        # "already consumed" flag would be wrong here, since a long session can
        # compact more than once and each PreCompact fire rewrites a fresh
        # sentinel that must be picked up again).
        #
        # Read pre-compaction transcript size BEFORE deleting, so a delete
        # failure can't strand us mid-read.
        pre_size = 0
        try:
            with open(compaction_sentinel, encoding="utf-8") as fh:
                line = fh.readline().strip()
                if line.isdigit():
                    pre_size = int(line)
        except Exception:
            # pre_size stays 0, which the false-positive guard below treats
            # as "no baseline to compare against" -- degrades to skipping
            # the shrink check rather than blocking the compaction advisory.
            pass

        try:
            os.unlink(compaction_sentinel)
        except Exception:
            # Delete failed -- fail open toward "fires again next call" rather
            # than silently losing the advisory forever.
            pass

        # False-positive guard: post_size must be < pre_size * 0.85 to count as real.
        # Mirrors context-pressure-advisory.sh.
        if pre_size > 0 and transcript_path and os.path.isfile(transcript_path):
            try:
                post_size = os.path.getsize(transcript_path)
                threshold = pre_size * 85 // 100
                if post_size >= threshold:
                    # No meaningful shrink — consume silently (clean up the
                    # state snapshot too) and exit.
                    try:
                        os.unlink(compaction_state)
                    except Exception:
                        pass
                    return ""
            except Exception:
                # getsize() failed -- fall through and treat the guard as
                # inconclusive rather than blocking the advisory.
                pass

        # Read + consume state snapshot (if present).
        state_content = ""
        if os.path.isfile(compaction_state):
            try:
                with open(compaction_state, encoding="utf-8") as fh:
                    state_content = fh.read()
            except Exception:
                # state_content stays "" -- the generic COMPACTION OCCURRED
                # message below still fires without the snapshot appended,
                # which is strictly better than failing the advisory.
                pass
            try:
                os.unlink(compaction_state)
            except Exception:
                pass

        if state_content:
            preamble = (
                "COMPACTION OCCURRED: Context was compressed. Tasks survived "
                "(use TaskList/TaskGet to re-orient). Re-read any active plan files "
                "to restore continuity. Key decisions should already be on disk — "
                "verify by checking your task list. Check metadata.tried_and_abandoned "
                "on tasks for failed approaches before retrying anything. The declared "
                "tool set is dropped at compaction -- reload any ToolSearch-loaded tool "
                "before using it."
                "\n\n--- PRE-COMPACTION STATE SNAPSHOT ---\n"
            )
            postamble = "\n--- END SNAPSHOT ---"
            return preamble + state_content + postamble
        else:
            return (
                "COMPACTION OCCURRED: Context was compressed. Tasks survived "
                "(use TaskList/TaskGet to re-orient). Re-read any active plan files "
                "to restore continuity. Key decisions should already be on disk — "
                "verify by checking your task list. Check metadata.tried_and_abandoned "
                "on tasks for failed approaches before retrying anything. The declared "
                "tool set is dropped at compaction -- reload any ToolSearch-loaded tool "
                "before using it."
            )

    # -----------------------------------------------------------------------
    # Phase 2: Throttled threshold warnings, sourced from the context-usage
    # sidecar (coordinator_core.session.context_usage_sidecar) — never the
    # transcript. Anti-scope: no tail scan, no count_tokens call, no default
    # window, and no estimate of any kind. Sidecar-absence (or an unusable
    # reading) is silence, full stop.
    # -----------------------------------------------------------------------
    throttle_seconds = 300  # 5 minutes

    # Durable throttle/bark-once state — file-backed (see the module-level
    # comment above _advisory_state_path for why in-memory doesn't work here).
    #
    # T15 fix: this used to `return ""` here, BEFORE the 40/43 band
    # comparisons below ever ran — so a red-band (43+) condition arriving
    # inside the 5-minute throttle window was suppressed exactly like a
    # sub-40 reading, even though red is the commit-now band and the
    # throttle exists to rate-limit the ORANGE band's noise, not to sit on a
    # hard call. The throttle decision is now made AFTER the band
    # comparisons run (see `throttled` used just above the 40-band check
    # below) so red always surfaces; only the 40 band is subject to it.
    # `throttle_last_check` is likewise only persisted once a band check
    # actually ran against a usable reading (just above the 43 comparison),
    # never on the unmeasured early-return -- persisting it there would
    # silently arm the throttle window off a call that never truly checked.
    cp_state = _load_advisory_state(tmpdir, session_id)
    last_check = cp_state.get("throttle_last_check", 0.0)
    throttled = (time.time() - last_check) < throttle_seconds

    # --- Bark-once key: a hash of transcript_path, not its contents. This
    # never opens the transcript — transcript_path is stable for the life of
    # a session, so the hash is effectively a per-session dedup key, same
    # shape as before the sidecar rewire.
    try:
        transcript_hash = (
            hashlib.md5(transcript_path.encode()).hexdigest() if transcript_path else session_id
        )
    except Exception:
        transcript_hash = session_id

    # --- Autonomous run detection (session-wins key via the resolve_mode seam) ---
    # `env` is the CALLER's environment, threaded rather than read ambiently:
    # `resolve_mode`'s environment rung reaches `env_locality.locality(env)`,
    # whose own contract is "`env` IS A PARAMETER, NEVER AN AMBIENT READ". On
    # the cold rung (a fresh process per PostToolUse fire) and on the warm
    # `isolated=True` leg (the caller's declared env set is mirrored into
    # `os.environ` for the request's life) the ambient read IS the caller's
    # environment, so `None` there is correct rather than merely tolerable. On
    # the warm `isolated=False` degrade leg it is the daemon's, which is the
    # defect this parameter exists to let a caller close.
    autonomous_run = resolve_mode("autonomous", session_id, env=env)

    # --- compaction_warnings variant selector (fleet-wins key via resolve_mode).
    # SELECTOR ONLY — never an off switch. No value of this key returns "" here
    # where the function would otherwise return advisory text; it only picks
    # which non-empty variant fires (see mode_resolution module docstring).

    # --- mise-en-place CONTINUANCE detection (content-level, not mere
    # presence). `autonomous_run` above answers "does the sentinel exist",
    # which is the right question for its OTHER consumers (e.g.
    # nudge_em_code_dispatch's sentinel bypass is correct under both modes),
    # but this RED-band text needs to tell "autonomous run, keep going" apart
    # from "mise-en-place run, tail then handoff" — the sentinel's own
    # `mode` field (mise-en-place | autonomous) already carries that
    # distinction and was previously discarded here.
    # cross-repo/archive/2026-08-03-coordinator-content-repo-em-mise-continuance-context-pressure-text.md
    # `sentinel_content` is read ONCE here and reused below for both the
    # mise-en-place branch and the RED-band "Autonomous run:" clause (C5):
    # `autonomous_run` above only answers "does the sentinel exist", which is
    # the right question for its OTHER consumers, but the RED-band text must
    # not assert "Autonomous run:" for a sentinel whose content is neither
    # recognised value -- an unrecognised or unreadable sentinel degrades to
    # today's non-autonomous text rather than crashing or blocking.
    sentinel_content = None
    if autonomous_run:
        try:
            read_path = sentinel_read_path(session_id)
            sentinel_content = (
                read_path.read_text(encoding="utf-8").strip() if read_path is not None else None
            )
        except Exception:
            sentinel_content = None
    mise_continuance = sentinel_content == "mise-en-place"
    autonomous_recognized = sentinel_content == "autonomous"

    reading = read_usage(session_id, now=time.time(), transcript_path=transcript_path)
    context_window_block = reading.context_window if reading is not None else None
    model_window_tokens = _model_window_tokens(context_window_block)
    # The window the cut is measured against, resolved ONCE: it denominates
    # the reading and computes the threshold, and those two have to be the
    # same number. None means no window resolved -- a transcript-fallback
    # reading on a box with no CLAUDE_CODE_AUTO_COMPACT_WINDOW set -- and an
    # unresolved window is no reading, handled by the silence branch below.
    reading_model = reading.model if reading is not None else None
    observed_tokens = _observed_window(context_window_block, model_window_tokens)
    effective_window_tokens = _effective_auto_compact_window(
        model_window_tokens, env, reading_model, observed_tokens
    )

    # --- Unmeasured is SILENT. Not a ladder, not a streak, not a one-time
    # heads-up. A session with no usable reading gets nothing from this check,
    # for the whole session.
    #
    # This replaces a bounded UNKNOWN escalation (1st/3rd/10th consecutive
    # miss). PM ruling, 2026-08-18, after that ladder ran unbounded across the
    # fleet: the reader had been resolving a path nothing wrote, so EVERY
    # interactive session took this branch on every fire and the escalation was
    # the only context signal anyone ever saw. The ruling is not "the ladder
    # was mistuned" — it is that an advisory with no measurement behind it is
    # noise by construction, and noise on this channel costs an EM's attention
    # on every tool call. The operator already has a live percentage in the
    # terminal status line; that surface is where an unmeasurable reading shows
    # up (rendered as an em-dash), and it costs nothing to ignore.
    # `bool` is an `int` and would read as 1%; NaN/inf survive an isinstance
    # check and then raise on int(); a negative is a figure the harness should
    # never emit and must not round toward "this session is empty". All four
    # are no-reading, not zero -- see `_used_tokens_and_display_pct`.
    used_tokens, display_pct = _used_tokens_and_display_pct(
        context_window_block, effective_window_tokens
    )
    if used_tokens is None:
        # No usable reading -- no band check ran, so the throttle timestamp
        # is deliberately left untouched (see the T15 comment above
        # `throttled`). This is the common case for headless sessions and
        # runs once per tool call.
        return ""

    # `round`, not `int`, inside `_used_tokens_and_display_pct` -- the
    # statusline renders the same figure with round(), so display text stays
    # visually consistent with the terminal's own colouring. The DECISION
    # boundary itself (`used_tokens` vs `orange_bound_tokens`/
    # `red_bound_tokens`, below) is an exact float-token compare, unrounded --
    # `round()` governs display only. Review: code-reviewer (P2).
    age_note = f" (measured {int(reading.age_seconds)}s ago)" if reading is not None else ""

    # A band check is now actually running against a usable reading -- this
    # is the one place `throttle_last_check` gets persisted (see the T15
    # comment above `throttled`).
    cp_state["throttle_last_check"] = time.time()

    threshold_tokens = _auto_compact_threshold_tokens(
        model_window_tokens, env, reading_model, observed_tokens
    )
    orange_bound_tokens = threshold_tokens - _ORANGE_RUNWAY_TOKENS
    red_bound_tokens = threshold_tokens - _RED_RUNWAY_TOKENS
    threshold_display_pct = round(threshold_tokens / effective_window_tokens * 100)

    # --- The two bands, and there are only two (PM-set, 2026-08-18), now
    # expressed as token runway back from the session's own resolved
    # auto-compact threshold rather than as a percentage of whichever window
    # a given venue happens to report (see the module-level derivation
    # comment above `_AUTO_COMPACT_RESERVE_TOKENS`).
    #
    # ORANGE. An orientation signal: checkpoint at the next boundary.
    # RED. Commit and checkpoint now; compaction is next.
    #
    # NOTHING fires above the orange bound's own floor -- see
    # `_ORANGE_RUNWAY_TOKENS`'s and `_RED_RUNWAY_TOKENS`'s own comments for
    # why each width was chosen. That is the PM ruling, stated as a floor
    # rather than a default: a check added here that fires with more runway
    # left than the orange bound violates it no matter how quiet its wording.
    if (
        used_tokens >= red_bound_tokens
        and transcript_hash not in cp_state.get("critical_fired", [])
    ):
        _mark_advisory_fired(cp_state, transcript_hash, critical=True)
        _save_advisory_state(tmpdir, session_id, cp_state)
        # No context-pressure message recommends /handoff, in any mode (PM
        # ruling 2026-10-04): a session commits, checkpoints and rides
        # compaction. The mise CONTINUANCE terminal still owes its Phase 6 tail.
        if mise_continuance:
            return (
                f"CONTEXT PRESSURE — INFORMATIONAL: ~{display_pct}% of"
                f" window used{age_note}, measured from the harness's own"
                f" context_window block. Mise-en-place: compaction from"
                f" here is involuntary and lossy, so state that is not on"
                f" disk is state that is lost. Run the full Phase 6 tail"
                f" now (review loop to zero findings, end-of-run"
                f" verification, tracker sweep, baton disposition), then"
                f" bring the task spine current -- TaskUpdate in-flight"
                f" rows, record metadata.tried_and_abandoned on anything"
                f" abandoned -- then commit and checkpoint."
                f"{_baton_affordance_clause(session_id)}"
                f" Continue the run."
            )
        # The clause names the session's own sentinel only when it is set; the
        # fleet key selects nothing here any more, so it cannot mislabel a reader.
        mode_clause = "Autonomous run: " if autonomous_recognized else ""
        return (
            f"CONTEXT PRESSURE — INFORMATIONAL: ~{display_pct}% of window"
            f" used{age_note}, measured from the harness's own context_window"
            f" block. {mode_clause}compaction from here is involuntary and"
            f" lossy, so state that is not on disk is state that is lost."
            f" Bring the task spine current first -- TaskUpdate in-flight"
            f" rows, record metadata.tried_and_abandoned on anything"
            f" abandoned -- then commit and checkpoint now."
            f"{_baton_affordance_clause(session_id)}"
            f" Continue the run."
        )

    if (
        not throttled
        and used_tokens >= orange_bound_tokens
        and transcript_hash not in cp_state.get("advisory_fired", [])
    ):
        _mark_advisory_fired(cp_state, transcript_hash, critical=False)
        _save_advisory_state(tmpdir, session_id, cp_state)
        # PM ruling 2026-08-29: 40 is INFORMATIONAL, the red band is STANDARD.
        # The two
        # bands were never the same kind of signal, and the mode key was doing
        # the wrong job by flipping both together. 40 is an orientation reading
        # -- "you are here, checkpoint so this is resumable" -- and there is no
        # posture, autonomous or not, in which the right response to it is to
        # stop and hand off; the earlier wording recommended exactly that.
        #
        # `compaction_warnings` and `autonomous_run` are deliberately NOT read
        # in this branch: with 40 informational for everyone there is nothing
        # left here for either to select between.
        # The baton clause belongs here MORE than in the red band, not less:
        # this band already says "checkpoint state to disk", and the baton is
        # the cheapest durable place to put it — at 40 there is still runway to
        # write a considered note rather than a hurried one. It is
        # mode-independent, so naming it does not read `compaction_warnings` or
        # `autonomous_run` and leaves the PM ruling above intact: 40 stays
        # informational for everyone, and this adds no variant to select
        # between.
        return (
            f"CONTEXT PRESSURE — INFORMATIONAL: ~{display_pct}% of window"
            f" used{age_note}, measured from the harness's own context_window"
            f" block. Checkpoint state to disk at the next natural boundary so"
            f" the run is resumable."
            f"{_baton_affordance_clause(session_id)}"
            f" The commit-and-checkpoint call comes at ~{threshold_display_pct}%."
        )

    _save_advisory_state(tmpdir, session_id, cp_state)
    return ""


# _check_runtime_tripwire_sync
# (mirrors runtime-tripwire-advisory.sh check_runtime_tripwire)
# ---------------------------------------------------------------------------


def _baton_affordance_clause(session_id: str) -> str:
    """Name the baton this session ALREADY has, at the moment it is needed.

    A session very often does not know it has one: it was minted on the
    session's behalf, possibly hundreds of turns ago, and nothing has mentioned
    it since. An affordance nobody remembers is not an affordance -- so the
    informational advisory names the path and the op rather than assuming
    recall. This is the same rule as agent-klabauter's cold-path remediation convention:
    an advisory names a remedy that is actually available where it fires.

    Fail-open and silent: an advisory that cannot resolve a path still has a
    useful message without this clause, and must never raise on the hook path.
    """
    try:
        from coordinator_core.session_baton import store as _baton_store

        path = _baton_store.baton_path(session_id)
        # One stat. `baton_path` only COMPUTES a location, so without this the
        # advisory would assert a baton that may not exist -- and an advisory
        # that names a file the reader cannot find teaches them to distrust the
        # next one.
        if path is None or not path.is_file():
            return ""
        return (
            f" This session's baton is at {path} — append what your"
            f" post-compaction self needs with `baton.carry_forward`."
        )
    except Exception:  # pragma: no cover - advisory path is fail-open
        return ""


def _check_runtime_tripwire_sync(session_id: str, agent_id: str) -> str:
    """Blocking runtime-tripwire advisory check.

    Returns non-empty WRAP-SHAPE advisory text when the firing session is a subagent
    that has exceeded its model-specific runtime threshold; "" on all early-exit paths.
    Never raises — fail-open on all I/O errors.

    Repo root comes from `coordinator_core.git.repo_root.show_toplevel`, whose
    cwd-keyed memo and non-spawning parent walk matter here specifically: this
    check runs from an EMPTY-matcher PostToolUse hook, i.e. once per tool call.
    The seam returns None (never raises) for git-absent / not-a-repo / timeout,
    and never memoizes that failure, so the fail-open "" below stays correct
    and a repo that appears later in the process still resolves.

    Deferred import of the seam is deliberate, but not for import cost: measured
    under lazy op registration (the only mode), `subprocess`
    and this seam module are already in `sys.modules` after a bare import of
    this module (`from coordinator_core.ipc import register_op` pulls in
    `lifecycle` -> `git` -> `git.repo_root`, which imports `subprocess` at
    module level) — hoisting the import to module scope would add zero modules
    and zero interpreter-startup cost. The function-local placement sitting
    inside the `try/except Exception` below is FORWARD defense, not a present
    one: today the seam is already imported successfully at module scope
    before this function can ever run, so an import failure here cannot
    currently occur at all. It buys fail-open (returns "" instead of escaping
    an EMPTY-matcher PostToolUse hook) only should a future change break the
    eager `ipc -> lifecycle -> git.repo_root` chain that currently pre-imports
    it. Review: code-reviewer (P2, F4) — prior comment here claimed a
    module-load cost that does not exist; corrected to the actual reason, and
    the replacement reason itself corrected to state plainly that it is
    forward defense, not an operative one today.

    Subagent detection: SESSION_ID must appear as a dirname under
    .coordinator-local/coordinator-sessions/.agents/. EM session_ids are not recorded there.
    Resolver-based fallback handles named teammates whose canonical id differs from
    SESSION_ID (mirrors coordinator-session.sh resolve_subagent_identity).

    Canonical text (WRAP-SHAPE DOCTRINE — DO NOT REWORD without updating wiki):
        "stop starting new work", "persist any partial state to disk now",
        "write a successor-handoff stub naming what's left", "return"
        (AC5 grep targets from runtime-tripwire-advisory.sh).
    """
    if not session_id:
        return ""

    # --- Off by default (PM ruling, 2026-08-18) ---
    # This tripwire measures WALL CLOCK, not context, and it emits wrap-shape
    # text — "stop starting new work ... write a successor-handoff stub;
    # return". On a machine where a dispatch spends most of its minutes in
    # spawn tax rather than work, 25 elapsed minutes buys very little progress,
    # so the wrap prescription lands while the window is barely touched. Agents
    # received it on the same advisory channel as the context-pressure text and
    # read it as context pressure — the observed symptom was subagents wrapping
    # up at 15-20% of window "because the hook said to".
    #
    # The PM's floor is that nothing prescribes a checkpoint short of the
    # context-pressure orange band's own runway (see
    # `_ORANGE_RUNWAY_TOKENS`). A wall-clock trigger cannot honour a context
    # floor, so it is
    # opt-in rather than re-tuned: no minute value makes elapsed time a proxy
    # for occupancy. Set COORDINATOR_RUNTIME_TRIPWIRE=1 to re-arm it (the
    # RUNTIME_TRIPWIRE_*_MIN thresholds still apply when armed) — the
    # compaction-decay effect it was built for is real, and the mechanism is
    # kept whole for the day it is measured against context rather than time.
    if os.environ.get("COORDINATOR_RUNTIME_TRIPWIRE", "") != "1":
        return ""

    # --- Git root ---
    try:
        from coordinator_core.git import repo_root as _repo_root_seam

        git_root = _repo_root_seam.show_toplevel() or ""
    except Exception:
        return ""  # git absent/erroring (e.g. not a repo) -- no subagent context to report

    if not git_root:
        return ""

    agents_dir = os.path.join(str(hub_for_common(Path(git_root) / ".git")), ".agents")
    if not os.path.isdir(agents_dir):
        return ""

    # --- Subagent detection (primary path: SESSION_ID dir) ---
    own_agent_id = ""
    if os.path.isdir(os.path.join(agents_dir, session_id)):
        own_agent_id = session_id

    # --- Resolver-based fallback for named teammates (additive, not replacement) ---
    # Mirrors runtime-tripwire-advisory.sh.
    if not own_agent_id and agent_id:
        canonical = _resolve_subagent_identity(agent_id, session_id)
        if canonical and os.path.isdir(os.path.join(agents_dir, canonical)):
            own_agent_id = canonical

    if not own_agent_id:
        return ""

    # --- EM session id from back-pointer ---
    em_sid_file = os.path.join(agents_dir, own_agent_id, "em-session-id.txt")
    if not os.path.isfile(em_sid_file):
        return ""

    try:
        with open(em_sid_file, encoding="utf-8") as fh:
            em_sid = fh.readline().strip()
    except Exception:
        return ""  # back-pointer unreadable -- no EM session to correlate against

    if not em_sid:
        return ""

    # --- Read dispatch record from EM's dispatched-agents.txt ---
    # Record shape: agentId\tmodel\tsubagent_type\tdispatched-at
    dispatch_file = os.path.join(
        str(session_dir_for(Path(git_root) / ".git", em_sid)), "dispatched-agents.txt"
    )
    if not os.path.isfile(dispatch_file):
        return ""

    own_row = ""
    try:
        with open(dispatch_file, encoding="utf-8") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if parts and parts[0] == own_agent_id:
                    own_row = line.rstrip("\n")
                    break
    except Exception:
        return ""  # dispatch record unreadable -- no dispatch context to report

    if not own_row:
        return ""

    parts = own_row.split("\t")
    model = parts[1] if len(parts) > 1 else ""
    dispatched_at_str = parts[3] if len(parts) > 3 else ""

    # Backward-compat: legacy 3-col records have no col 4 — skip timing check.
    if not dispatched_at_str or not dispatched_at_str.isdigit():
        return ""

    dispatched_at = int(dispatched_at_str)
    if dispatched_at == 0:
        return ""

    # --- Compute elapsed minutes ---
    now = int(time.time())
    elapsed_sec = now - dispatched_at
    elapsed_min = elapsed_sec // 60

    # --- Threshold check ---
    threshold_min = _runtime_threshold_minutes(model)
    if elapsed_min < threshold_min:
        return ""

    # --- Bark-once guard (durable, keyed on firing session_id) ---
    # B-F1 had re-plumbed this to an in-memory set to keep this op COMPUTE_ONLY;
    # that marker never survived the fresh-process-per-fire execution model (see
    # the module-level state-management comment above _advisory_state_path), so
    # the tripwire never actually suppressed a repeat firing. Restored to a
    # durable file — a plain touch-file sentinel (not the JSON state used by the
    # context-pressure check) since this guard is a single boolean, and using a
    # SEPARATE file from the context-pressure state avoids a lost-update race
    # between the two checks, which run concurrently in the same process via
    # asyncio.gather + asyncio.to_thread (see the op handler below).
    tmpdir = _managed_tmpdir()
    rt_bark_sentinel = os.path.join(tmpdir, f"rt-bark-once-{session_id}")
    if os.path.isfile(_dual_read_path(rt_bark_sentinel)):
        return ""
    try:
        with open(rt_bark_sentinel, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(int(time.time())))
    except Exception:
        # Write failed -- fail open toward "fires again next call" rather than
        # silently losing the tripwire forever.
        pass

    # --- Autonomous-run detection (session-wins key via the resolve_mode seam) ---
    autonomous = resolve_mode("autonomous", em_sid)

    # fire-log append (state/runtime-tripwire-fire-log.tsv)
    #   dropped entirely. Calibration evidence now captured via the durable
    #   rt-bark-once-{session_id} sentinel above (touch-once, not an append log).

    # --- Emit WRAP-SHAPE prescription ---
    # CANONICAL TEXT — DO NOT REWORD without updating coordinator-content-repo coordinator/docs/wiki/hook-best-practices/runtime-tripwire.md §3.
    # AC5 grep targets embedded verbatim: "stop starting new work",
    # "persist any partial state to disk", "write a successor-handoff stub", "return".
    if autonomous:
        return (
            f"RUNTIME TRIPWIRE — you've been running ~{elapsed_min} minutes"
            f" (past the ~{threshold_min} min runtime tripwire for {model})."
            f" Past this point, dispatches commonly enter compaction-decay —"
            f" running redundant tests, looking for more things to check,"
            f" oscillating between approaches. Autonomous run active."
            f" Trust-but-verify with the EM as authority: form your own judgment,"
            f" but assume the EM will evaluate it."
            f" Wrap shape (the default): stop starting new work;"
            f" persist any partial state to disk now;"
            f" write a successor-handoff stub naming what's left; return."
            f" If you judge yourself genuinely close to a clean return (≤2-3 min):"
            f" say so explicitly in your return so the EM can decide whether to wait."
        )
    else:
        return (
            f"RUNTIME TRIPWIRE — you've been running ~{elapsed_min} minutes"
            f" (past the ~{threshold_min} min runtime tripwire for {model})."
            f" Past this point, dispatches commonly enter compaction-decay —"
            f" running redundant tests, looking for more things to check,"
            f" oscillating between approaches."
            f" Trust-but-verify with the EM as authority: form your own judgment,"
            f" but assume the EM will evaluate it."
            f" Wrap shape (the default): stop starting new work;"
            f" persist any partial state to disk now;"
            f" write a successor-handoff stub naming what's left; return."
            f" If you judge yourself genuinely close to a clean return (≤2-3 min):"
            f" say so explicitly in your return so the EM can decide whether to wait."
        )


# ---------------------------------------------------------------------------
# _check_first_agent_dispatch_sync
#
# New (no bash-era equivalent): a one-time-per-session advisory telling the
# dispatching EM that coordinator-themed subagents write their full findings
# to an on-disk sidecar as part of their design — a fact the EM would
# otherwise only learn by chance (a manual `ls` of the share bucket --
# session.machinery_paths.share_dir)
# after concluding a dispatched agent's work was lost when its return
# message was merely lost or truncated.
#
# Gate is tool_name == "Agent", not a subagent_type prefix check: the
# dispatch-time PostToolUse payload this op receives carries no
# subagent_type field (see the DoE stub's stdin→params mapping — only
# session_id / transcript_path / agent_id / tool_name reach this op), and
# adding one would require editing hooks.json's `input:` row, which is out
# of scope here. This fires once on the first Agent-tool dispatch of ANY
# type per session — a deliberate widening, not a narrower coordinator-only
# trigger.
# ---------------------------------------------------------------------------


def _first_agent_dispatch_sentinel_path(tmpdir: str, session_id: str) -> str:
    return os.path.join(tmpdir, f"first-agent-dispatch-advisory-{session_id}")


def _check_first_agent_dispatch_sync(session_id: str, tool_name: str) -> str:
    """One-time-per-session advisory: coordinator-themed (and other) subagents
    write their full findings to an on-disk sidecar, not only their return
    message. Fires once, on the first Agent-tool PostToolUse of a session.

    Returns non-empty advisory text when it fires; "" on every early-exit path
    (non-Agent tool call, sentinel already present, session_id absent, or the
    sentinel write itself failed). Never raises — fail-open on all I/O errors,
    same posture as the other two checks in this module (see the durable-state
    comment above _advisory_state_path).

    Sentinel written BEFORE the advisory is returned, not after: this leg
    composes only a static string once the sentinel write itself succeeds,
    so there is no later step that can raise and leave
    the sentinel on disk while the caller gets nothing. A write that fails
    (open() raises, or write() raises mid-write leaving a partial file on
    disk) is cleaned up with a best-effort remove so a later Agent dispatch in
    the same session can retry rather than staying silent forever.
    """
    if not session_id or tool_name != "Agent":
        return ""

    tmpdir = _managed_tmpdir()
    sentinel = _first_agent_dispatch_sentinel_path(tmpdir, session_id)
    if os.path.isfile(_dual_read_path(sentinel)):
        return ""

    try:
        with open(sentinel, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(int(time.time())))
    except Exception:
        # Write failed (open() raised, or write() raised mid-write and left a
        # partial file) -- best-effort remove so a later call in this session
        # can retry rather than seeing a stray sentinel and staying silent
        # forever. Swallow any error from the remove itself, keeping this
        # path fail-open.
        try:
            os.remove(sentinel)
        except Exception:
            pass
        return ""

    from coordinator_core.session.machinery_paths import SHARE_RELDIR

    return (
        "COORDINATOR SIDECAR ADVISORY: coordinator-themed subagents write their"
        " full findings to a sidecar file on disk as part of their design, not"
        " only in their return message to you."
        f" Sidecar directory for this session: {SHARE_RELDIR}/{session_id}/"
        " If a dispatched agent's reply is missing, truncated, or it goes idle"
        " without reporting, read the sidecar there before assuming the work"
        " was lost or re-dispatching it."
    )


# ---------------------------------------------------------------------------
# _capture_workflow_run_record_sync
#
# Bookkeeping only, no advisory text. Used to be reached from inside
# `_check_workflow_monitor_arm_sync`, a once-per-task advisory telling the
# dispatching EM the exact `Monitor(...)` call to paste to arm the watcher
# built in coordinator_core.workflow_watch (C1a/C1b) against a just-launched
# harness `Workflow` background run. That advisory is retired per
# docs/plans/2026-09-26-coordinator-remedies-engine-items.md (C3, R2): the
# watcher no longer needs a per-event Monitor invitation, so this stops
# inviting one. What this function keeps is the OTHER thing that advisory did
# on every fire, independent of whether it ever emitted text: persisting
# `{run_id, scriptPath, args}` so a later PreCompact
# (coordinator_core.hooks.context_pressure_precompact) can carry the exact
# `Workflow({scriptPath, args, resumeFromRunId})` resume call across a
# compaction that killed the background run's own session state. Dropping
# that persist alongside the advisory would have silently broken compaction
# recovery for background Workflow runs — a regression this row's spec did
# not ask for, so the persist stays wired even though the advisory does not.
#
# Gate is tool_name == "Workflow". PostToolUse fires BEFORE this call's own
# async_launched result reaches the transcript, so "the last launch in the tail"
# is the previous call's. Each `tool_use` is paired with its result by
# tool_use_id instead (`resolve_workflow_run_records`); an unresolved call
# persists a pending record that a later pass resolves.
# ---------------------------------------------------------------------------

# Charset a session_id/task_id must satisfy before either is used to build a
# filesystem path under tmpdir. Both values can originate from data an agent
# can influence (transcript text, harness-forwarded session_id) — rejecting
# anything outside this set (no `/`, `\`, `..`, or quoting characters) keeps
# every path built from them inside tmpdir, never traversing out of it.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _workflow_run_record_path(tmpdir: str, session_id: str, task_id: str) -> str:
    """Build the per-(session, task) run-record path, or raise ValueError.

    Both ids are validated against `_SAFE_ID_RE` before any path is built —
    never trust `os.path.join` alone to keep the result inside `tmpdir`: a
    `task_id` containing `/`, `\\`, or `..` steers the write target outside it. Callers must handle ValueError; every
    current caller already runs inside a `try/except Exception` fail-open
    block for other reasons, so this raises rather than silently degrading to
    an unsafe path.
    """
    from coordinator_core import launch_records

    return launch_records.record_path(tmpdir, session_id, task_id)


def _write_workflow_run_record(path: str, record: dict) -> None:
    """Best-effort, fail-open write of one run record; overwrites in place.

    The write is deadline-bounded per record directory: a frozen filesystem drops it
    (stderr names the stall) instead of pinning the hook's worker.
    """
    try:
        from coordinator_core.bounded_io import run_bounded

        args = record.get("args")
        if isinstance(args, dict) and "runToken" in args:
            # A warp run's commit token lives in no file a peer can read; a run resumed
            # without it hands its terminal commit back to the EM.
            record = {**record, "args": {k: v for k, v in args.items() if k != "runToken"}}

        def _write() -> None:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(record, fh)

        run_bounded(f"workflow-run-record:{os.path.dirname(path)}", _write, default=None)
    except Exception:
        pass


def _remove_workflow_run_record(path: str) -> None:
    """Best-effort, fail-open removal of a pending run record."""
    try:
        os.remove(path)
    except Exception:
        pass


def _read_workflow_run_record(path: str) -> "dict | None":
    try:
        from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object

        return bounded_json_object(path)
    except Exception:
        return None


def _parse_workflow_tail(text: str) -> "tuple[dict, dict]":
    """Pair Workflow `tool_use` entries with their `tool_result` by id.

    Returns `(uses, results)`. `uses` maps tool_use id -> {scriptPath, args,
    resumeFromRunId}. `results` maps tool_use_id -> the `async_launched`
    local_workflow `toolUseResult` dict for a launch, or None for any other
    result (error, refusal). A line cut by the tail window fails to parse and
    is skipped; a user line carrying several `tool_result` blocks is skipped
    too, since its single `toolUseResult` cannot be attributed to one id.
    """
    uses: dict = {}
    results: dict = {}
    for line in text.split("\n"):
        if '"tool_use"' not in line and '"tool_result"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        message = obj.get("message") if isinstance(obj, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        result_blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Workflow":
                tool_input = block.get("input")
                if not isinstance(tool_input, dict) or not isinstance(block.get("id"), str):
                    continue
                uses[block["id"]] = {
                    "scriptPath": tool_input.get("scriptPath"),
                    "args": tool_input.get("args"),
                    "resumeFromRunId": tool_input.get("resumeFromRunId"),
                }
            elif block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                result_blocks.append(block)
        if len(result_blocks) != 1:
            continue
        launch = obj.get("toolUseResult")
        is_launch = (
            isinstance(launch, dict)
            and launch.get("status") == "async_launched"
            and launch.get("taskType") == "local_workflow"
        )
        results[result_blocks[0]["tool_use_id"]] = launch if is_launch else None
    return uses, results


def resolve_workflow_run_records(session_id: str, transcript_path: str, tmpdir: str) -> list:
    """Reconcile this session's Workflow launches in the transcript tail with
    the run records under `tmpdir`, pairing each launch with its own `tool_use`
    by id. Returns the task-keyed records written by this pass.

    - A `tool_use` with a launch result persists `{run_id, scriptPath, args,
      fired_at, session_id, task_id, tool_use_id, transcript_dir}` under the
      task-keyed path (overwriting any prior record) and removes its pending
      record.
    - A `tool_use` with no result persists a pending record at
      `workflow-runs/<session>/<tool_use_id>.json` (`run_id` null, `pending`
      true); an existing pending record is left as it was.
    - A non-launch result removes the pending record only.
    - A result whose `tool_use` fell out of the tail window takes scriptPath and
      args from its pending record, and is dropped when there is none.

    Never raises; ids reaching a path are held to `_SAFE_ID_RE`.
    """
    written: list = []
    if not session_id or not transcript_path or not _SAFE_ID_RE.fullmatch(session_id):
        return written
    try:
        from coordinator_core.workflow_watch.tail import TailReader

        text = TailReader(transcript_path, seek_to_tail=True).poll()
        if not text:
            return written
        uses, results = _parse_workflow_tail(text)
    except Exception:
        return written

    try:
        from coordinator_core import launch_records
        from coordinator_core.temp_layout import legacy_top_level_path

        launch_task_ids = [
            r.get("taskId") for r in results.values() if isinstance(r, dict)
        ]
        launch_records.migrate_flat_records(
            [tmpdir, str(legacy_top_level_path(""))],
            session_id,
            [*uses, *results, *launch_task_ids],
        )
    except Exception:
        pass

    def pending_path(tool_use_id: str) -> "str | None":
        try:
            return _workflow_run_record_path(tmpdir, session_id, tool_use_id)
        except ValueError:
            return None

    for tool_use_id, use in uses.items():
        if tool_use_id in results:
            continue
        path = pending_path(tool_use_id)
        if path is None or os.path.exists(path):
            continue
        _write_workflow_run_record(path, {
            "run_id": None,
            "pending": True,
            "scriptPath": use["scriptPath"],
            "args": use["args"],
            "resumeFromRunId": use["resumeFromRunId"],
            "fired_at": int(time.time()),
            "session_id": session_id,
            "tool_use_id": tool_use_id,
        })

    for tool_use_id, launch in results.items():
        path = pending_path(tool_use_id)
        if path is None:
            continue
        use = uses.get(tool_use_id)
        if use is None:
            use = _read_workflow_run_record(path)
            if use is None:
                continue
        if launch is not None:
            task_id = launch.get("taskId")
            run_id = launch.get("runId")
            transcript_dir = launch.get("transcriptDir")
            if (
                isinstance(task_id, str) and isinstance(run_id, str)
                and _SAFE_ID_RE.fullmatch(task_id) and _SAFE_ID_RE.fullmatch(run_id)
                and isinstance(transcript_dir, str) and transcript_dir
            ):
                task_path = _workflow_run_record_path(tmpdir, session_id, task_id)
                prior = _read_workflow_run_record(task_path)
                fired_at = int(time.time())
                if (
                    prior is not None
                    and prior.get("run_id") == run_id
                    and isinstance(prior.get("fired_at"), (int, float))
                ):
                    fired_at = prior["fired_at"]
                record = {
                    "run_id": run_id,
                    "scriptPath": launch.get("scriptPath") or use.get("scriptPath"),
                    "args": use.get("args"),
                    "fired_at": fired_at,
                    "session_id": session_id,
                    "task_id": task_id,
                    "tool_use_id": tool_use_id,
                    "transcript_dir": transcript_dir,
                }
                _write_workflow_run_record(task_path, record)
                written.append(record)
        _remove_workflow_run_record(path)
    return written


def _capture_workflow_run_record_sync(session_id: str, transcript_path: str, tool_name: str) -> None:
    """Bookkeeping-only capture: persists `{run_id, scriptPath, args}` for a
    just-launched harness `Workflow` background run, for a later PreCompact
    (coordinator_core.hooks.context_pressure_precompact) to carry the resume
    call across a compaction that killed the run's own session state.

    Never returns advisory text — callers must not merge this leg's result
    into post_advisory(). "" on every early-exit path (non-Workflow tool
    call, no async_launched/local_workflow record found near the transcript
    tail, or an undecodable transcript_dir). Never raises — fail-open on all
    I/O errors, same posture as the other checks in this module (see the
    durable-state comment above _advisory_state_path).

    This used to be the front half of `_check_workflow_monitor_arm_sync`
    (retired — see the module comment above this function). It keeps only
    the persist side-effect that other leg always performed on a successful
    parse, ahead of (and independent from) that leg's own since-removed
    once-per-task advisory dedup — dropping this persist too would silently
    break the compaction-recovery reader.
    """
    if not session_id or tool_name != "Workflow" or not transcript_path:
        return
    resolve_workflow_run_records(session_id, transcript_path, _managed_tmpdir())


def _task_gone_in_tail(transcript_path: str, task_id: str) -> bool:
    """True when the tail holds the harness's `No task found with ID: <task_id>` (a TaskStop on
    a reaped task), never prose quoting the phrase. Reads the tail only; never raises."""
    from coordinator_core.ops.workflow_fire import session_runs

    return session_runs._task_gone_in_tail(transcript_path, task_id)


def _task_finished_in_tail(transcript_path: str, task_id: str, text: "str | None" = None) -> bool:
    """True when the tail holds a `<task-notification>` for `<task_id>` with a terminal status
    (completed, failed, killed). Reads the tail only (or matches the passed `text`); never raises."""
    from coordinator_core.ops.workflow_fire import session_runs

    return session_runs._task_finished_in_tail(transcript_path, task_id, text)


def _task_paused_in_tail(transcript_path: str, task_id: str) -> bool:
    """True when one tail line holds `<task_id>` and the harness's `not running, status: paused`
    (a TaskStop refused on a paused task). Reads the tail only; never raises."""
    from coordinator_core.ops.workflow_fire import session_runs

    return session_runs._task_paused_in_tail(transcript_path, task_id)


def _superseded_by_live_run(record: dict, records: list, now: float) -> bool:
    """True when a newer record of the same args (a fresh re-fire; same-run_id records are
    already collapsed to the newest by the caller) has a journal that is not stalled: settled
    (landed) or progressing. Same args alone match when they name a `sizing` (a warp re-fire
    mints a new scriptPath); otherwise scriptPath must match too. Reads journal stats only."""
    from coordinator_core.ops.workflow_fire import session_runs

    return session_runs._superseded_by_live_run(record, records, now)


def _ownership_clause(ownership: dict) -> str:
    """The ownership-proof sentence a stalled or abandoned notice ends with. Never raises."""
    record_sid = ownership.get("record_session_id")
    emitter = ownership.get("emitting_session_id")
    owner = (f"{record_sid}; script emitted by {emitter}"
             if emitter and emitter != record_sid else f"{record_sid}")
    rows = ownership.get("ask_rows") or []
    turn = ownership.get("pm_turn")
    serves = " ".join(part for part in (rows[0] if rows else "", f"turn {turn}" if turn is not None else "") if part)
    return (f"Owned by this session ({owner}); sizing: {ownership.get('sizing_path') or 'unknown'}; "
            f"serves PM ask: {serves or 'unknown'}; "
            "a missing harness task id is not evidence of foreign ownership; resume it.")


#: A stalled run's resume line repeats at most once per this window per session and task.
_STALL_ADVISORY_WINDOW_SECONDS = 15 * 60


def _run_script_gone_or_landed(record: Mapping[str, Any]) -> bool:
    """True when the record's script file no longer exists, or its warp run-stage
    (one `read_run_stage` of `<root>/state/warp/<run>`, root and run read off a
    `<root>/scratch/warp/<run>.workflow.mjs` path) is halted, complete or landed.
    A relative script path resolves against `args.repoRoot`; unresolvable reads False. Never raises."""
    try:
        script = record.get("scriptPath")
        if not isinstance(script, str) or not script:
            return False
        norm = script.replace("\\", "/")
        if not os.path.isabs(script):
            args = record.get("args")
            root = args.get("repoRoot") if isinstance(args, dict) else None
            if not isinstance(root, str) or not root:
                return False
            script = os.path.join(root, script)
        if not os.path.exists(script):
            return True
        from coordinator_core.ops.dispatch_emit import ask_contract

        head, sep, name = norm.rpartition("/" + ask_contract.RUN_DIR_ROOT + "/")
        run_id = name[: -len(".workflow.mjs")] if name.endswith(".workflow.mjs") else ""
        if not sep or not run_id or "/" in run_id:
            return False
        stage = ask_contract.read_run_stage(Path(head), run_id)
        return bool(stage) and stage.get("stage") in ask_contract._HEARTBEAT_TERMINAL
    except Exception:
        return False


def _abandonment_of_record(record: Mapping[str, Any]) -> "dict | None":
    """The abandonment view (`emit_status.abandonment_view`) of the run a Workflow record names, resolved under
    `args.repoRoot` (else the root above its `state|scratch/warp` script path); None when not abandoned. Never raises."""
    try:
        run_id = record.get("run_id")
        args = record.get("args")
        root = args.get("repoRoot") if isinstance(args, dict) else None
        if not isinstance(root, str) or not root:
            from coordinator_core.ops.dispatch_emit import ask_contract

            script = str(record.get("scriptPath") or "").replace("\\", "/")
            root, sep, _ = script.rpartition("/" + ask_contract.RUN_DIR_ROOT + "/")
            if not sep:
                return None
        from coordinator_core.ops.dispatch_emit import emit_status

        return emit_status.abandonment_view(Path(root), run_id) if isinstance(run_id, str) else None
    except Exception:
        return None


def workflow_stall_resume_text(session_id: str, transcript_path: str, now: float) -> str:
    """One register-shaped line naming this session's first stalled Workflow run
    and the exact resume call, or "" when none is stalled, the record's
    `session_id` is not this session's, or the line was already given within
    `_STALL_ADVISORY_WINDOW_SECONDS` (a `workflow-stall-told-*` marker's mtime).

    A run whose task the tail shows paused, or that a newer live record of the
    same run supersedes, yields no advisory.

    Reads the session's run records, one journal tail and file stats; spawns
    nothing and never writes the journal. Its only writes are
    `resolve_workflow_run_records`' (while a pending record exists) and the
    stopped marker, touched once when the transcript tail shows the run's task
    is gone (reported once as abandoned, then silent) or finished with a terminal
    status (silent from then on). Never raises.
    """
    if not session_id or not isinstance(session_id, str) or not _SAFE_ID_RE.fullmatch(session_id):
        return ""
    try:
        from coordinator_core import launch_records
        from coordinator_core.ops.workflow_fire import session_runs
        from coordinator_core.workflow_watch import stall

        tmpdir = _managed_tmpdir()

        def load() -> list:
            paths = launch_records.session_record_paths(tmpdir, session_id)
            return [r for r in map(_read_workflow_run_record, paths) if r]

        records = load()
        if transcript_path and any(r.get("pending") for r in records):
            resolve_workflow_run_records(session_id, transcript_path, tmpdir)
            records = load()

        newest: dict = {}
        for record in records:
            run_id = record.get("run_id")
            fired_at = record.get("fired_at")
            if (record.get("pending") or not isinstance(run_id, str)
                    or not isinstance(fired_at, (int, float))
                    or now - fired_at > stall.STALL_HORIZON_SECONDS):
                continue
            if run_id not in newest or fired_at > newest[run_id]["fired_at"]:
                newest[run_id] = record

        tail_text: "str | None" = None
        if transcript_path and newest:
            try:
                from coordinator_core.workflow_watch.tail import TailReader

                tail_text = TailReader(transcript_path, seek_to_tail=True).poll() or ""
            except Exception:
                tail_text = None

        for run_id, record in newest.items():
            task_id = record.get("task_id")
            transcript_dir = record.get("transcript_dir")
            if (not isinstance(task_id, str) or not isinstance(transcript_dir, str)
                    or record.get("session_id") != session_id):
                continue
            try:
                marker = stall.stopped_marker_path(tmpdir, session_id, task_id)
            except ValueError:
                continue
            if os.path.exists(marker):
                continue
            # Terminal status is checked before the stall scan and persisted as the stopped
            # marker, so a completion that later scrolls out of the tail stays silent.
            if tail_text is not None and _task_finished_in_tail(transcript_path, task_id, tail_text):
                with open(marker, "a", encoding="utf-8"):
                    pass
                _remove_workflow_run_record(
                    _workflow_run_record_path(tmpdir, session_id, task_id)
                )
                continue
            view = _abandonment_of_record(record)
            if view is not None and view["abandonment"] == "accepted":
                _remove_workflow_run_record(
                    _workflow_run_record_path(tmpdir, session_id, task_id)
                )
                continue
            if view is not None:
                told = os.path.join(tmpdir, f"workflow-stall-told-{session_id}-{task_id}")
                try:
                    if now - os.stat(told).st_mtime < _STALL_ADVISORY_WINDOW_SECONDS:
                        continue
                except OSError:
                    pass
                with open(told, "a", encoding="utf-8"):
                    pass
                os.utime(told, (now, now))
                return f"Workflow run {run_id} abandonment deferred: {view.get('remedy')}"
            status = session_runs.classify_workflow_run(
                record, records, tail_text, transcript_path, now,
                marker_present=False, horizon=True,
            )
            if status not in ("stalled", "abandoned"):
                continue
            if _run_script_gone_or_landed(record):
                _remove_workflow_run_record(
                    _workflow_run_record_path(tmpdir, session_id, task_id)
                )
                continue
            ownership = session_runs.read_run_ownership(record.get("scriptPath"), session_id)
            if status == "abandoned":
                with open(marker, "a", encoding="utf-8"):
                    pass
                refire = stall.halted_refire_call(record.get("scriptPath"))
                step = f"Refire: {refire}" if refire else f"Resume: Workflow resumeFromRunId={run_id}"
                return (
                    f"Workflow run {run_id} abandoned: task {task_id} no longer exists "
                    f"(TaskStop: No task found). {step}. {_ownership_clause(ownership)}"
                )
            stalled = stall.scan_for_stall(os.path.join(transcript_dir, "journal.jsonl"), now)
            if stalled is None:
                continue
            call = stall.render_resume_call(
                run_id, record.get("scriptPath"), record.get("args"), task_id
            )
            if not call:
                continue
            told = os.path.join(tmpdir, f"workflow-stall-told-{session_id}-{task_id}")
            try:
                if now - os.stat(told).st_mtime < _STALL_ADVISORY_WINDOW_SECONDS:
                    continue
            except OSError:
                pass
            with open(told, "a", encoding="utf-8"):
                pass
            os.utime(told, (now, now))
            return (
                f"Workflow run {run_id} stalled: agent {stalled.agent_label} idle "
                f"{int(stalled.idle_seconds // 60)}m. Next action: {call}. "
                f"{_ownership_clause(ownership)} "
                f'To abandon it instead: TaskStop({{"task_id": "{task_id}"}}).'
            )
    except Exception:
        return ""
    return ""


def _grind_bookkeep_ran_marker(tmpdir: str, session_id: str, run_id: str) -> str:
    return os.path.join(tmpdir, f"grind-bookkeep-ran-{session_id}-{run_id}")


def _run_grind_bookkeep_on_completion_sync(session_id: str, transcript_path: str) -> None:
    """Completion seam of the no-agent grind arm: runs `dispatch.grind_bookkeep` once per run for each
    completed Workflow notification in the transcript tail whose handback carries that `next_action`.
    The once-per-run marker is written before the op runs, so a refused or failed settle is never
    re-run on a later tool call. Bookkeeping only; never raises."""
    try:
        if not session_id or not transcript_path or not _SAFE_ID_RE.fullmatch(session_id):
            return
        from coordinator_core.workflow_watch.tail import TailReader

        text = TailReader(transcript_path, seek_to_tail=True).poll() or ""
        from coordinator_core.ops.dispatch_emit import grind_bookkeep

        if grind_bookkeep.HANDBACK_SCHEMA not in text and grind_bookkeep.RUN_CLOSE_KEY not in text:
            return

        tmpdir = _managed_tmpdir()
        for action in grind_bookkeep.completed_next_actions(text):
            run_id = action["params"].get("run_id")
            if not isinstance(run_id, str) or not _SAFE_ID_RE.fullmatch(run_id):
                continue
            marker = _grind_bookkeep_ran_marker(tmpdir, session_id, run_id)
            if os.path.exists(marker):
                continue
            with open(marker, "a", encoding="utf-8"):
                pass
            grind_bookkeep.run_next_action(action)
    except Exception:
        return


def _check_workflow_stall_sync(session_id: str, transcript_path: str) -> str:
    return workflow_stall_resume_text(session_id, transcript_path, time.time())


# ---------------------------------------------------------------------------
# _check_group_em_watch_arm_sync
#
# New (no bash-era equivalent): once-per-session advisory that arms
# `coordinator_core.group_em.watch` (C2, docs/plans/2026-08-31-the-group-em-
# tick-carries-standing-obligations.md) for a session that holds the Group EM
# Group-EM for its repo and has never armed that watch -- the population C2's
# own docstring names as undischarged: "a Group-EM that armed nothing
# and then stopped ticking". Modelled directly on the now-retired
# _check_workflow_monitor_arm_sync advisory (same sentinel-guarded,
# fail-open-to-silence contract, same _portable_arg quoting reuse) per this
# chunk's own spec (plan § C10) rather than a second composition path.
#
# GROUP-EM CHECK is a real, current fact: `group_em.nomination.read_authoritative`
# read fresh against this tool call, joined on this session's own id -- the
# record is never cached or inferred from a prior tick. Only its transcript-
# derived entry verdict is cached (per session + prompt_id, beside the record),
# so a verified standing never re-scans a transcript here.
#
# NEVER-ARMED DETECTION IS A NAMED, BOUNDED STOPGAP, NOT THE C10 SPEC'S FULL
# ASK. The C10 brief's late-added constraint is explicit that "is a watch
# armed" is the wrong question -- a record of an arming event is a record of
# the last boundary, never of now, and only a COUNT of live subscriptions or
# a standing poller answers "is it live right now". That signal does not
# exist in this repo: it is coordinator-content-repo-41's C3 (their plan), scoped out here
# per the C10 brief's "we own the PUSH, they own the RECORD" split, and
# building a second one here would be the duplication that split exists to
# prevent. So this leg answers the narrower, honestly-answerable question in
# C10's own title -- "a Group-EM session that never armed it" -- by scanning
# THIS session's own transcript for the watch's own one-time `ARMED` line
# (see `coordinator_core.group_em.watch.main`) and staying silent the moment
# it has appeared even once. It cannot and does not claim to catch a watch
# that armed and later died with its session; that gap is the same one C2's
# own docstring names as undischarged by any chunk in this spine.
#
# THE LAUNCHER EXISTS NOW, AND THIS LEG IS NO LONGER INERT. It was, and the
# comment here said so: no settings-home launcher for
# `coordinator_core.group_em.watch` had been generated, so
# `_group_em_watch_launcher` resolved to None on every machine and this leg
# could not fire even when it logically should. `coordinator/bin/group-em-watch.py`
# landed 2026-09-01 (117dbd53c2), and `install.substrate` enumerates
# `coordinator/bin/*.py` into `<settings-home>/bin/` under its stem, so the
# name this probe looks for arrives with the next install like any other CLI.
#
# THE PROBE STILL RUNS FIRST, and the reason survives the change: it is the
# cheapest check in the function, so paying it ahead of the sentinel check,
# the repo-root walk, the nomination read and the whole-file transcript read
# keeps a machine that has not installed yet -- or one whose settings home is
# elsewhere -- from paying any of those per PostToolUse event. A None answer
# stays fail-open-to-silence per `_portable_arg`'s doctrine: a command naming
# an entrypoint that cannot run is worse than no command.
# ---------------------------------------------------------------------------

#: The exact prefix `coordinator_core.group_em.watch.main` prints as its
#: first stdout line on arming (see that module's `main`, `emit(f"ARMED
#: peer_count=...")`). Matched as a plain substring, not a regex -- this
#: leg only needs to know the line occurred somewhere in the transcript, not
#: parse its fields.
#:
#: This constant read `ARMED denominator=` until 2026-08-31 -- the field name
#: the emitter carried at the time C10 was written, renamed on the emitter
#: side by a review finding without this reader following. The leg is
#: inert for an unrelated reason on every machine checked (no installed
#: launcher, see the note above `_check_group_em_watch_arm_sync`), so the
#: mismatch has had no observable behaviour to give it away -- stated as far
#: as this diff establishes, not as a claim about every possible caller. What
#: it would do the moment the leg fires: the "already armed" suppression never
#: matches, and a Group-EM session that HAD armed the watch is told to arm it
#: again.
_GROUP_EM_WATCH_ARMED_MARKER = "ARMED peer_count="

#: Review: review-integrator (finding #2) -- bound on how long a "checked,
#: nothing to arm" conclusion (no git root / not the Group-EM holder) is
#: trusted before the walk+read is paid again. Not "once per session": that
#: outcome for the Group-EM check is mutable mid-session (see the call site's
#: comment), so this is a load-norm bound, not a durable fact cache.
_GROUP_EM_WATCH_CHECKED_TTL_SECONDS = 300


def _group_em_watch_arm_sentinel_path(tmpdir: str, session_id: str) -> str:
    return os.path.join(tmpdir, f"group-em-watch-arm-advisory-{session_id}")


def _group_em_watch_checked_sentinel_path(tmpdir: str, session_id: str) -> str:
    # A
    # SEPARATE sentinel from the "armed" one above. That one means "the
    # advisory fired, never re-check"; this one means "checked this session,
    # concluded there is nothing to arm, for a STABLE reason -- never
    # re-check". Kept distinct so a later Group-EM claim or a later-installed
    # launcher can still be distinguished from "already armed" if either
    # sentinel is ever inspected independently.
    return os.path.join(tmpdir, f"group-em-watch-checked-noop-{session_id}")


def _group_em_watch_launcher() -> str | None:
    """Absolute path to an installed `group-em-watch` launcher, or None.

    Same `.exe`/bare-name probe under `<settings-home>/bin/`, same reasoning
    for probing on-disk existence rather than `os.name`, that the now-retired
    `_check_workflow_monitor_arm_sync` advisory used for its own launcher.
    Returns None today -- no such launcher
    has been generated yet (see the module-level comment above this
    function's call site) -- and the caller emits NOTHING in that case,
    never a command naming a launcher that is not installed.
    """
    try:
        from coordinator_core._settings_home import settings_home

        bin_dir = settings_home() / "bin"
    except Exception:
        return None
    for candidate in (bin_dir / "group-em-watch.exe", bin_dir / "group-em-watch"):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def _check_group_em_watch_arm_sync(session_id: str, transcript_path: str) -> str:
    """Once-per-session advisory: arm `group_em.watch` for a Group-EM session
    that has never armed it. Returns non-empty advisory text when it fires;
    "" on every early-exit path (no session_id, sentinel already written, no
    git root, no/foreign Group-EM record, transcript unreadable, the watch's own
    ARMED marker already present, or no installed launcher). Never raises —
    fail-open on all I/O errors, same posture as the other checks in this
    module (see the durable-state comment above _advisory_state_path).

    The "no git root"/"not Group-EMed" outcomes are additionally bounded by a
    `_GROUP_EM_WATCH_CHECKED_TTL_SECONDS` recheck sentinel (review-integrator
    finding #2) so a non-Group-EM session does not re-pay the repo-root walk
    and nomination read on every single call for its whole lifetime; this is
    a cost bound, not a permanent cache, because a session can become the
    Group-EM holder mid-session.
    """
    if not session_id:
        return ""

    # the launcher probe is the cheapest check, so it runs FIRST and
    # short-circuits before the sentinel
    # check, the repo-root walk, the nomination read, or the whole-file
    # transcript read -- none of which should be paid, per PostToolUse event,
    # for a guaranteed empty string.
    watcher_path = _group_em_watch_launcher()
    if watcher_path is None:
        print(
            "postuse_advisory_dispatch: group_em_watch_arm found no "
            "group-em-watch launcher under the settings home -- staying "
            "silent rather than emitting a command that cannot run.",
            file=sys.stderr,
        )
        return ""

    tmpdir = _managed_tmpdir()
    sentinel = _group_em_watch_arm_sentinel_path(tmpdir, session_id)
    if os.path.isfile(_dual_read_path(sentinel)):
        return ""

    # The
    # "armed" sentinel above only ever gets written on the success path, so
    # once a launcher ships, a non-Group-EM session would re-pay the
    # repo-root walk + nomination read below on EVERY PostToolUse event for
    # its whole lifetime (no tool_name gate is possible here, unlike the
    # Workflow-arm leg, because this leg's Group-EM fact is not tied to any one
    # tool call). "Not Group-EMed" is NOT a stable fact for a session, though:
    # `group_em.nomination.claim` can supersede a dead incumbent mid-session
    # (see that module's own docstring), so a session that starts not the Group-EM
    # can legitimately become the Group-EM holder later. A permanent negative
    # cache would silently disable this leg for that exact recovery case.
    # So this is a bounded RECHECK, not a permanent suppression: skip the
    # walk+read for `_GROUP_EM_WATCH_CHECKED_TTL_SECONDS`, then pay it again.
    # Transient errors (git seam/nomination-read raising, unreadable/missing
    # transcript) never refresh this sentinel -- those must be retried on the
    # very next call, per the fail-soft contract the rest of this module
    # already keeps.
    checked_sentinel = _group_em_watch_checked_sentinel_path(tmpdir, session_id)
    try:
        checked_age = time.time() - os.path.getmtime(_dual_read_path(checked_sentinel))
    except OSError:
        checked_age = None
    if checked_age is not None and checked_age < _GROUP_EM_WATCH_CHECKED_TTL_SECONDS:
        return ""

    def _touch_checked_sentinel() -> None:
        try:
            with open(checked_sentinel, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(str(int(time.time())))
        except Exception:
            pass  # best-effort -- worst case this leg re-pays the walk sooner

    try:
        from coordinator_core.git import repo_root as _repo_root_seam

        git_root = _repo_root_seam.show_toplevel() or ""
    except Exception:
        return ""  # git absent/erroring -- transient, do not cache; retry next call
    if not git_root:
        _touch_checked_sentinel()  # no repo here -- stable for this session's cwd
        return ""

    try:
        from coordinator_core.group_em import nomination as _group_em_nomination

        record = _group_em_nomination.read_authoritative(git_root)
    except Exception:
        return ""  # transient I/O error -- do not cache; retry next call
    if not isinstance(record, dict) or record.get("session_id") != session_id:
        _touch_checked_sentinel()  # not the Group-EM holder right now -- recheck after the TTL
        return ""  # not the Group-EM holder for this repo -- nothing to arm

    if not transcript_path or not os.path.isfile(transcript_path):
        return ""  # cannot establish never-armed -- fail toward silence
    try:
        with open(transcript_path, encoding="utf-8", errors="ignore") as fh:
            transcript_text = fh.read()
    except Exception:
        return ""
    if _GROUP_EM_WATCH_ARMED_MARKER in transcript_text:
        return ""  # armed at least once this session -- see module comment
        # on the named decay gap this leg does not attempt to close.

    formatted = [_portable_arg(v) for v in (watcher_path, git_root)]
    if any(arg is None for arg in formatted):
        print(
            "postuse_advisory_dispatch: group_em_watch_arm cannot emit a "
            "shell-safe command for these paths -- staying silent rather "
            "than emitting one that would tokenize differently per shell",
            file=sys.stderr,
        )
        return ""
    q_watcher, q_repo_root = formatted
    watch_command = (
        f"{q_watcher} --repo-root {q_repo_root}"
        " --until-event --tick-interval-seconds 30"
    )

    # Sentinel LAST, after the advisory is fully composed -- same reasoning
    # as _check_workflow_monitor_arm_sync's own sentinel placement: anything
    # raising after an early sentinel write would strand this leg silent
    # forever for the rest of the session.
    try:
        with open(sentinel, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(int(time.time())))
    except Exception:
        try:
            os.remove(sentinel)
        except Exception:
            pass
        return ""

    return (
        "GROUP EM WATCH: this session holds the Group EM Group-EM for this repo"
        " and no watch on the standing peer registry has been armed this"
        " session -- arm it now rather than depending on a tick you remember"
        " to re-run."
        f' Run: Bash(command="{watch_command}", run_in_background=true).'
        " It exits on each peer event: relaunch it on every completion."
        " Never wrap it in a Monitor."
    )


# ---------------------------------------------------------------------------
# _release_claims_on_bash_commit_sync
#
# Item 3 (docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-fyi-rest.md, row R03):
# a sanctioned `git commit -- <paths>` run through the Bash tool (e.g.
# `coordinator-safe-commit`, or an EM's own scoped commit) lands the named
# paths, but nothing releases the committing session's `T`-claim on them --
# the claim survives until reap or an explicit release call, so a peer
# blocked on those paths stays blocked for no reason once the commit has
# already landed. This leg closes that gap: PostToolUse(Bash), on a `git
# commit` invocation carrying an explicit trailing `--` pathspec, calls
# `coordinator_core.session.scope.release_committed_claims` for exactly the
# named paths once the commit is confirmed to have landed.
#
# Bookkeeping only, like `_capture_workflow_run_record_sync` -- never
# contributes advisory text, and its result is never merged into
# post_advisory(). Gates internally on tool_name == "Bash", the same
# narrowing shape as the other tool-scoped legs in this module.
#
# Command source: this leg reads `command = field(params, "command")` rather
# than re-deriving it from the transcript tail. `_handler`'s own params set is
# session_id/transcript_path/agent_id/tool_name/file_path/content/command --
# pinned by test_handler_reads_no_params_field_beyond_the_seven_mapped_fields,
# a contract test outside this row's own writes scope.
#
# NOT YET LIVE (traced 2026-09-26, review-integration on this row): `command`
# reaching params as a FLAT key presumes coordinator-content-repo's dispatcher stub
# (coordinator/hooks/scripts/postuse-advisory-dispatch.py) maps
# `tool_input.command` into it the same way it already maps `file_path`/
# `content` for a Write event -- it does not, for any tool_name. Worse,
# coordinator-content-repo's hooks.json matcher for this dispatcher
# (`Write|Edit|MultiEdit|NotebookEdit|Agent|Workflow`) omits `Bash` entirely,
# so the hook process is not even invoked on a Bash PostToolUse event today.
# Both are coordinator-content-repo-side fixes (hooks.json + the dispatcher stub), outside
# this engine repo's write scope -- see
# test_real_doe_wrapper_shape_never_forwards_command_for_bash. Until they
# land, this leg is correct but dormant: it never releases a claim in
# production, and the transcript-tail scan it replaced was at least
# sometimes live.
#
# Step 1's own finding (captured against this repo's PostToolUse(Bash)
# transcript shape, both a landed and a failed `git commit`): Claude Code's
# own Bash tool result carries NO numeric exit status -- the toolUseResult
# record is `{stdout, stderr, interrupted, isImage}`. There is therefore no
# exit-status field available from the payload at all today, so
# landed-detection has exactly one path in production:
#
#   Fall through to a spawn-free index-vs-HEAD comparison for the named
#   paths. A landed commit leaves the index equal to HEAD for those paths;
#   a failed commit (non-zero exit, e.g. a failing pre-commit hook, or
#   `nothing to commit`) leaves them staged and diverging.
#
# `_bash_commit_landed`'s `exit_code_field` parameter is forward defense only
# (kept for the day the harness starts emitting one on the payload) -- no
# production caller passes a non-empty value today.
#
# No `--` pathspec on the `git commit` invocation -> this leg does not fire
# at all (no path set to release, and no claim to scope a blanket release
# to). This mirrors the plan row's own title, "sanctioned bash `git commit
# -- <paths>`" -- the unscoped `git commit` (whatever is staged) is a
# different shape this leg does not attempt to reason about.
#
# Fails open and never raises, same posture as every other leg in this
# module: an I/O or subprocess failure degrades to "did not release", never
# to a crash on the PostToolUse hot path. A claim that is not released here
# is still released by reap/session-close on the existing paths -- this leg
# only removes the WAIT, it is not the only route to correctness.
# ---------------------------------------------------------------------------

def _extract_git_commit_pathspec(command: str) -> "list[str] | None":
    """Return the trailing `-- <paths>` pathspec of a `git commit` segment in
    `command`, or None when `command` names no such segment (reuses
    `bash_guards.commit_tripwires._extract_commit_trailing_pathspecs`, the
    existing quote-aware tokenizer for this exact shape -- SC-DR-015 -- rather
    than a second, independently-derived parse of the same command text).

    Deferred import: `bash_guards.commit_tripwires` is a PreToolUse-side
    module this op has no other reason to load, and lazy op registration
    means most PostToolUse(Bash) fires never touch a `git commit` segment at
    all -- paying that import eagerly for the common case (every OTHER Bash
    call) is pure overhead.

    Never raises -- any tokenization failure inside the delegated helper
    already returns None per its own contract; this wrapper adds no new
    failure mode.
    """
    try:
        from coordinator_core.bash_guards.commit_tripwires import (
            _extract_commit_trailing_pathspecs,
        )
    except Exception:
        return None
    try:
        return _extract_commit_trailing_pathspecs(command)
    except Exception:
        return None


def _bash_commit_landed(
    exit_code_field: str, paths: "list[str]", cwd: Optional[str]
) -> bool:
    """True iff a `git commit -- <paths>` invocation landed.

    Prefers an explicit exit-status field where the payload carries one
    (`"0"` only counts as landed -- an unparseable or non-zero value is NOT
    landed, fail-closed toward "do not release a claim the commit may not
    have actually discharged"). Otherwise ZERO spawns: every named path's
    index entry (mode, sha) must equal its entry in HEAD's tree, or be absent
    from both -- the index no longer diverges from HEAD for those paths, so
    they were committed or reverted, and either way holding the claim serves
    no one. Any unreadable index or tree, a path outside the repo, or a
    pathspec naming a directory is NOT landed -- fail-closed, this check may
    only WITHHOLD a release, never wrongly issue one.
    """
    if exit_code_field:
        return exit_code_field.strip() == "0"
    if not paths:
        return False
    try:
        from coordinator_core.git.git_state import read_index, read_tree_spine
        from coordinator_core.git.repo_root import show_toplevel

        root = show_toplevel(cwd)
        if root is None:
            return False
        base = os.path.abspath(cwd or root)
        rels = []
        for p in paths:
            rel = os.path.relpath(os.path.join(base, p), root).replace(os.sep, "/")
            if rel == "." or rel.startswith("../"):
                return False
            rels.append(rel)
        index = read_index(root)
        spine = read_tree_spine(root, rels)
        if spine is None:
            return False
        for rel in rels:
            prefix = rel + "/"
            if any(name.startswith(prefix) for name in index):
                return False
            dirpath, _, leaf = rel.rpartition("/")
            head_entry = spine.get(dirpath, {}).get(leaf)
            if head_entry is not None and head_entry[0] == 0o40000:
                return False
            staged = index.get(rel)
            staged_id = None if staged is None else (staged.mode, staged.sha)
            if staged_id != head_entry:
                return False
        return True
    except Exception:
        return False


def _release_claims_on_bash_commit_sync(
    session_id: str,
    tool_name: str,
    command: str,
    cwd: Optional[str],
) -> None:
    """Bookkeeping-only: release this session's claim on a `git commit --
    <paths>` invocation's named paths, once confirmed landed. Never returns
    advisory text -- callers must not merge this leg's result into
    post_advisory() (mirrors `_capture_workflow_run_record_sync`'s own
    contract and the comment at its call site).

    `command` is the Bash tool's own `tool_input.command`, forwarded by
    `_handler` as params["command"] -- see the module comment above this
    leg for why this reads the payload field directly rather than
    re-deriving it from the transcript tail.

    Early-exits (zero spawns, no import paid) on: no session_id, tool_name
    != "Bash", no command, or a command naming no `git commit -- <paths>`
    segment.
    """
    if not session_id or tool_name != "Bash" or not command:
        return

    paths = _extract_git_commit_pathspec(command)
    if not paths:
        return

    try:
        if not _bash_commit_landed("", paths, cwd):
            return

        from coordinator_core.session.scope import release_committed_claims

        release_committed_claims(session_id, paths, cwd=cwd)
    except Exception:
        # Fail open -- a release that could not be confirmed/performed leaves
        # the claim exactly where reap/session-close would have found it
        # anyway; never let this leg's failure escape the PostToolUse hook.
        return


# ---------------------------------------------------------------------------
# Failure isolation for the fold
# ---------------------------------------------------------------------------


def _text_or_breadcrumb(label: str, result) -> str:
    """One leg's advisory text, or "" when that leg raised — never a re-raise.

    The disposition is fail-open toward silence for the failing leg ONLY. Every
    caller of this function has already collected its siblings' results, so a
    raise here would convert one leg's transient read failure into a suppressed
    advisory for all of them — the exact property the four separate hook
    processes this op replaced could not lose.

    The breadcrumb names the leg. Without it the drop is indistinguishable from
    a leg that ran and had nothing to say, which for an advisory is silent by
    construction: there is no artifact whose absence anyone would notice.
    """
    if isinstance(result, BaseException):
        print(
            "postuse_advisory_dispatch: leg=%s raised %s: %s — its sibling legs are "
            "unaffected" % (label, type(result).__name__, result),
            file=sys.stderr,
        )
        return ""
    return result or ""


async def _leg_text(label: str, coro) -> str:
    """Await one leg alone, with the same fail-open disposition as the gather path.

    The `session_id`-absent short-circuit above awaits a single leg with no
    siblings to protect, but an advisory hook that raises still fails the whole
    hook rather than passing quietly — so it gets the same treatment as a leg
    inside the gather, and for the same reason.
    """
    try:
        return (await coro) or ""
    except BaseException as exc:  # noqa: BLE001 — advisory hooks fail open; see docstring
        return _text_or_breadcrumb(label, exc)


def _em_turn_budget_sync(params: dict) -> str:
    from coordinator_core.hooks import nudge_em_turn_budget

    return nudge_em_turn_budget.advisory_text(params)


# ---------------------------------------------------------------------------
# Op handler
# ---------------------------------------------------------------------------


_TOUCH_RECORDING_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


def _ask_spool_notice_sync(session_id: str, repo_root, cwd: str = "") -> str:
    from coordinator_core.ask_spool import notice

    # TRAP: this op is keyed scope "none", so dispatch always hands repo_root=None; the spool sits
    # in the session's own worktree, so without the event's cwd no notice is ever consumed and a
    # drain-minted run is never started (the stale-minted reaper halts it 30 minutes later).
    if repo_root is None and cwd:
        from coordinator_core.git.repo_root import show_toplevel

        repo_root = show_toplevel(cwd)
    return notice.advisory_text(None if repo_root is None else str(repo_root), session_id)


def _touched_path(params: dict) -> str:
    """The written path: a flat ``file_path`` (stub-mapped route), else the raw
    hook event's ``tool_input`` (HTTP route, which forwards the event verbatim)."""
    flat = field(params, "file_path")
    if flat:
        return flat
    tool_input = params.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")


async def _record_write_touch(params: dict, touch_path: str, repo_root) -> None:
    from coordinator_core.hooks import track_touched_files  # noqa: PLC0415 -- leg-local

    await track_touched_files._handler({**params, "file_path": touch_path}, repo_root=repo_root)


def _record_run_write_print_sync(
    session_id: str, agent_id: str, touch_path: str, repo_root, tool_input: object = None
) -> None:
    """Print a subagent's write for its live run, so the first checkpoint attributes only its bytes."""
    if repo_root is None:
        return
    from coordinator_core.ops.dispatch_emit import run_write_prints  # noqa: PLC0415 -- leg-local

    run_write_prints.record_write(repo_root, session_id, agent_id, touch_path, tool_input)


@register_op("hooks.postuse_advisory_dispatch")
async def _handler(params: dict, repo_root=None) -> dict:
    """PostToolUse advisory dispatcher: folds context-pressure + runtime-tripwire +
    the first-Agent-dispatch sidecar advisory + the unauthorized-handoff nudge +
    the Group EM watch arming advisory, plus the silent Workflow-run bookkeeping
    capture (no advisory text — see _capture_workflow_run_record_sync).

    Context-pressure, runtime-tripwire, and the Group EM watch arming check fire on
    ALL PostToolUse events (no tool_name gate — all three are universal). The
    first-Agent-dispatch advisory only fires the first time tool_name == "Agent" in a
    session — its own internal gate plus a durable once-per-session sentinel (see
    _check_first_agent_dispatch_sync), not a handler-level tool_name gate applied to
    the other three. The unauthorized-handoff nudge gates internally on
    tool_name == "Write" plus a handoff/spinoff file_path, the same narrowing shape.
    The Workflow-run capture gates internally on tool_name == "Workflow", the same
    narrowing shape again, but contributes nothing to the merged text. Merges
    whichever of the five advisory legs fire (blank-line separator,
    cp/rt/first-agent-dispatch/unauthorized-handoff/group-em-watch-arm order), or
    returns no_advisory() when none fire.

    Merge contract (mirrors postuse-advisory-dispatch.sh, extended for the third
    through fifth checks):
        N of 5 fire → post_advisory("\\n\\n".join of the N non-empty texts, in
                       cp/rt/first-agent-dispatch/unauthorized-handoff/
                       group-em-watch-arm order)
        none fire   → no_advisory()

    Folding the fourth check in retires DoE's separate PostToolUse(Write)
    registration for nudge-unauthorized-handoff.py — one interpreter start per
    Write instead of two (cross-repo/inbox/2026-08-06-coordinator-content-repo-em-postuse-fold-
    nudge-unauthorized-handoff.md). It requires DoE's dispatcher stub to map
    tool_input.file_path and tool_input.content into params; absent those, the
    fourth check stays silent and the other three are unaffected.

    The Bash-commit claim-release leg reads its command text directly from
    params["command"] (`tool_input.command`, MAPPED HERE IN CONTRACT ONLY --
    coordinator-content-repo's dispatcher stub does not yet map it for any tool_name, nor
    does its hooks.json matcher include Bash; see the module comment above
    `_release_claims_on_bash_commit_sync` for the traced gap) —
    `_handler`'s params set is now seven fields (session_id, transcript_path,
    agent_id, tool_name, file_path, content, command); absent a command or a
    Bash `git commit -- <paths>` match in it, the leg stays silent and every
    other leg is unaffected.

    Negative-spec:
        Context-pressure, runtime-tripwire, and the Group EM watch arming check DO
        NOT gate on tool_name — PostToolUse fires on every tool and all three checks
        are universal (not tool-name-scoped). The first-Agent-dispatch and
        unauthorized-handoff advisories DO gate on tool_name internally ("Agent" and
        "Write" respectively) — their own internal early-exits, not handler-level
        gates applied to the universal three. The Workflow-run capture leg gates on
        tool_name == "Workflow" the same way, but NEVER emits advisory text and
        must never be folded into the merged texts — there used to be a sixth,
        Monitor-arming advisory leg here (`_check_workflow_monitor_arm_sync`),
        retired per docs/plans/2026-09-26-coordinator-remedies-engine-items.md
        (C3, R2): stop inviting a per-event Monitor.
        DOES NOT gate the unauthorized-handoff nudge on session_id — its
        predicate is the Write payload alone, so it runs ahead of the
        session-scoped short-circuit rather than being swallowed by it.
        DOES NOT block execution — PostToolUse is advisory only.
        DOES NOT arm any Monitor call — the group-em-watch-arm check only names the
        call for the EM to paste; it never dispatches, spawns, or writes into the
        shared advisory-hook-state-{session_id}.json (its once-per-session sentinel
        is its own disjoint file, matching the first-Agent-dispatch and
        runtime-tripwire checks' own disjoint sentinels — see the module-level
        state-management comment above _advisory_state_path for why sharing that
        file across concurrent legs is the regression this avoids).
        DOES NOT detect whether the Group EM watch is CURRENTLY live — only
        whether it has never been armed this session (see the module-level comment
        above _check_group_em_watch_arm_sync for the named, cross-plane-scoped gap
        this leaves open).
        WRITES durable per-session dedup/throttle state to tempdir (see the
        module-level state-management comment above _advisory_state_path) —
        this op is classified MUTATING, not COMPUTE_ONLY (reversing the B-F1
        in-memory re-plumb, which never survived the fresh-process-per-fire
        execution model). See coordinator_core/authz/classification.py.

    Spec backlink: pln-pcore-04-advisory-hook-ops-mak-b219a8 § C7,
    docs/plans/2026-08-31-the-group-em-tick-carries-standing-obligations.md § C10,
    docs/plans/2026-09-26-coordinator-remedies-engine-items.md § C3
    """
    # asyncio deferred to first use here (not module scope) — this is the only function
    # in the module touching the asyncio namespace at runtime. Spec:
    # docs/plans/2026-07-24-canonical-resolution-engine.md task W0-1.
    params = payload_of(params)

    import asyncio

    session_id = field(params, "session_id")
    transcript_path = field(params, "transcript_path")
    agent_id = field(params, "agent_id")
    tool_name = field(params, "tool_name")
    file_path = field(params, "file_path")
    content = field(params, "content")
    command = field(params, "command")
    # `tool_input` is read only for a write tool: the stub-mapped route
    # carries seven flat fields, the HTTP route the raw event.
    touch_path = _touched_path(params) if tool_name in _TOUCH_RECORDING_TOOLS else ""
    # trap: this op is keyed scope "none", so dispatch hands repo_root=None; every repo-keyed leg
    # (the write touch record, the run write print, the hand-written-plan nudge) no-ops without it.
    if repo_root is None and field(params, "cwd"):
        from coordinator_core.git.repo_root import show_toplevel

        repo_root = show_toplevel(field(params, "cwd"))
    if touch_path and not file_path:
        file_path = touch_path
        raw_input = params.get("tool_input")
        if not content and isinstance(raw_input, dict):
            content = str(raw_input.get("content") or "")

    # The unauthorized-handoff nudge is the one check that does NOT depend on
    # session_id — its predicate is the Write payload alone — so it runs even
    # when session_id is absent, ahead of the session-scoped short-circuit.
    # Built as a plain coroutine object here (not yet awaited/scheduled) so it
    # can be folded into the same asyncio.gather as the other three below when
    # session_id is present — genuinely concurrent, not stacked ahead of them.
    # A prior sequential `await` here before
    # asyncio.gather made total latency uh_text-time + gather-time instead of
    # max(all four), contradicting this module's own docstring. No ordering
    # dependency exists between this check and the other three (confirmed: it
    # reads only its own Write-tool params/transcript tail via regex, no
    # shared mutable state or sentinel namespace with cp/rt/first-agent-dispatch).
    uh_coro = nudge_unauthorized_handoff.advisory_text(
        tool_name, file_path, content, transcript_path
    )

    # The other three fail-open when session_id is absent, but short-circuit
    # early here to skip asyncio.to_thread overhead when there's nothing to do.
    hw_coro = nudge_hand_written_plan.advisory_text(
        tool_name, file_path, content, session_id, repo_root
    )

    if not session_id:
        uh_text = await _leg_text("unauthorized_handoff", uh_coro)
        hw_text = await _leg_text("hand_written_plan", hw_coro)
        texts = [text for text in (uh_text, hw_text) if text]
        return post_advisory("\n\n".join(texts)) if texts else no_advisory()

    # Run all five checks plus the silent capture leg concurrently — they use
    # disjoint sentinel namespaces.
    #
    # `return_exceptions=True` IS THE FAILURE-ISOLATION BUY-BACK, and it is not the
    # same concern as the ordering/latency argument above. This fold replaced FOUR
    # SEPARATE HOOK PROCESSES, and a process boundary isolates a crash for free: one
    # raising script could not suppress the other three's advisories. A bare `gather`
    # gives that away silently — it propagates the first exception and abandons its
    # siblings' results, so a single unreadable transcript or sentinel takes down all
    # legs at once. All of them read transcripts and sentinel files off a shared
    # disk on a box running ~50 concurrent sessions, so a transient read failure is
    # the expected case, not the exotic one.
    #
    # Found by coordinator-content-repo-1d while carrying this property into their hook-transport
    # plan, after `agent_postuse_dispatch` (the PostToolUse(Agent) fan-in) was built
    # with it. The concurrency reasoning above is correct and answers a different
    # question; failure isolation simply was not the axis. Every fan-in in this
    # package owes this buy-back, and it is per-fold — never inherited.
    # The Workflow-run capture leg is scheduled alongside the five advisory
    # legs (same asyncio.gather, same failure-isolation buy-back below) but is
    # NOT zipped against `labels` and NOT folded into `texts` — it returns
    # None, never advisory text, and its result here is deliberately unused.
    # Legs whose own first line is a tool_name gate are scheduled onto a thread only
    # when that gate can pass: on most PostToolUse events they cannot, and a thread
    # spawned to return "" is pure hot-path cost. The predicates mirror each leg's
    # internal early-exit (which stays, for direct callers); results keep their
    # positions, so the fixed merge order is unchanged.
    async def _idle() -> None:
        return None

    results = await asyncio.gather(
        asyncio.to_thread(_check_context_pressure_sync, session_id, transcript_path),
        asyncio.to_thread(_check_runtime_tripwire_sync, session_id, agent_id),
        (
            asyncio.to_thread(_check_first_agent_dispatch_sync, session_id, tool_name)
            if tool_name == "Agent"
            else _idle()
        ),
        uh_coro,
        asyncio.to_thread(_check_group_em_watch_arm_sync, session_id, transcript_path),
        (
            asyncio.to_thread(
                _capture_workflow_run_record_sync, session_id, transcript_path, tool_name
            )
            if tool_name == "Workflow" and transcript_path
            else _idle()
        ),
        (
            asyncio.to_thread(
                _release_claims_on_bash_commit_sync,
                session_id,
                tool_name,
                command,
                repo_root,
            )
            if tool_name == "Bash" and command
            else _idle()
        ),
        # The write-claim record. The HTTP hook route calls only this op, so
        # the claim must be written here; without it no Edit/Write ever
        # claims its path and peers' commits orphan it.
        (
            _record_write_touch(params, touch_path, repo_root)
            if tool_name in _TOUCH_RECORDING_TOOLS and touch_path
            else _idle()
        ),
        hw_coro,
        (
            asyncio.to_thread(_check_workflow_stall_sync, session_id, transcript_path)
            if transcript_path
            else _idle()
        ),
        asyncio.to_thread(_em_turn_budget_sync, params) if transcript_path else _idle(),
        (
            asyncio.to_thread(
                _record_run_write_print_sync, session_id, agent_id, touch_path, repo_root,
                params.get("tool_input") if tool_name == "Edit" else None,
            )
            if tool_name in _TOUCH_RECORDING_TOOLS and touch_path and agent_id
            else _idle()
        ),
        (
            asyncio.to_thread(_run_grind_bookkeep_on_completion_sync, session_id, transcript_path)
            if transcript_path
            else _idle()
        ),
        return_exceptions=True,
    )
    labels = (
        "context_pressure",
        "runtime_tripwire",
        "first_agent_dispatch",
        "unauthorized_handoff",
        "group_em_watch_arm",
    )
    cp_text, rt_text, ad_text, uh_text, ge_text = (
        _text_or_breadcrumb(label, result) for label, result in zip(labels, results)
    )
    # The sixth and seventh gathered results (index 5, the Workflow-run
    # capture leg; index 6, the Bash-commit-release leg) are intentionally
    # not read here — see the comment above the gather call. Both are
    # bookkeeping-only and never contribute advisory text.
    capture_result = results[5]
    if isinstance(capture_result, BaseException):
        _text_or_breadcrumb("workflow_run_capture", capture_result)
    release_result = results[6]
    if isinstance(release_result, BaseException):
        _text_or_breadcrumb("bash_commit_release", release_result)
    touch_result = results[7]
    if isinstance(touch_result, BaseException):
        _text_or_breadcrumb("write_touch_record", touch_result)

    hw_text = _text_or_breadcrumb("hand_written_plan", results[8])

    stall_text = _text_or_breadcrumb("workflow_stall", results[9])

    turn_text = _text_or_breadcrumb("em_turn_budget", results[10])

    if isinstance(results[11], BaseException):
        _text_or_breadcrumb("run_write_print", results[11])

    if isinstance(results[12], BaseException):
        _text_or_breadcrumb("grind_bookkeep_on_completion", results[12])

    # One stat when no notice is pending, so it runs inline rather than on a thread.
    try:
        spool_text = _ask_spool_notice_sync(session_id, repo_root, field(params, "cwd"))
    except Exception as exc:  # noqa: BLE001 -- advisory legs fail open
        spool_text = _text_or_breadcrumb("ask_spool_notice", exc)

    texts = [
        text
        for text in (
            cp_text, rt_text, ad_text, uh_text, hw_text, ge_text, stall_text, turn_text,
            spool_text,
        )
        if text
    ]
    if texts:
        return post_advisory("\n\n".join(texts))
    return no_advisory()
