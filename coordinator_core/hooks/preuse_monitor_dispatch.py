"""PreToolUse(Monitor) guidance for threshold watches and timer-only waits (the timer branch has no DoE-script counterpart)."""

from __future__ import annotations

import re

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.hooks._envelope import context_only
from coordinator_core.ipc import register_op

_UNBOUNDED_SOURCE = re.compile(
    r"""(?x)
    (?<![\w-]) tail \s+ (?:-\w*[fF]\w* | --follow\b | -[-\w=\s]*?\s-\w*[fF]\w*)
    | (?<![\w-]) while \s+ (?: true | : | \[\s*1\s*\] ) \s* [;\n]
    | (?<![\w-]) until \s+ false \s* [;\n]
    | (?<![\w-]) for \s* \(\( \s* ; \s* ; \s* \)\)
    """
)

_THRESHOLD_FILTER = re.compile(
    r"""(?x)
    (?<![\w-]) e?grep \b [^|;\n]*? (?: \s-\w*m\s*\d+ | \s--max-count | \s-\w*q\b | \s--quiet )
    | (?<![\w-]) head \s+ -(?:n\s*)?1\b
    | (?<![\w-]) sed \s [^|;\n]*? \bq\b
    | (?<![\w-]) awk \s [^|;\n]* (?: [<>]=?\s*\d | NR\s*==\s*\d | \bexit\b )
    | \s-(?:gt|ge|lt|le)\s
    | \(\( [^)]*? [<>]=? [^)]* \)\)
    """
)

_TIMER_ONLY = re.compile(r"\s*sleep[ \t]+[0-9]+(?:\.[0-9]+)?[smhd]?(?:[ \t]*(?:;|&&)[ \t]*echo[ \t]+[A-Za-z0-9_.-]+)?\s*")
TIMER_ONLY_ADVISORY = (
    "This Monitor command only delays a wake. Wait for the existing task's completion notification "
    "or use one bounded foreground wait. Reuse that task; starting another timer creates another wake."
)

ADVISORY = (
    "Monitor tripwire shape detected: an unbounded source (tail -f / while true) feeding a filter "
    "that emits only when a threshold trips. Monitor wakes the session at its 30-minute cap even "
    "when nothing tripped. Use a Bash call with run_in_background: true running a loop that (1) "
    "exits on the trip, (2) exits when the watched job ends, and (3) prints its reason as its "
    "last line, so the one completion notification is the whole wake. Example: "
    "`while kill -0 \"$WATCHED_PID\" 2>/dev/null; do "
    "if grep -q 'FAILED' build.log; then echo 'tripped: FAILED in build.log'; exit 0; fi; "
    "sleep 30; done; echo 'watched job ended without a trip'`. "
    "Keep Monitor for per-occurrence streams (CI step results, each log error)."
)


def classify(command: object) -> bool:
    """True when `command` is an unbounded source piped to a threshold-only filter."""
    if not isinstance(command, str) or not command.strip():
        return False
    return bool(_UNBOUNDED_SOURCE.search(command) and _THRESHOLD_FILTER.search(command))


@register_op("hooks.preuse_monitor_dispatch")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    tool_name = params.get("tool_name")
    if tool_name is not None and tool_name != "Monitor":
        return no_advisory()
    tool_input = params.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, str) and _TIMER_ONLY.fullmatch(command):
        return context_only("PreToolUse", TIMER_ONLY_ADVISORY)
    if not classify(command):
        return no_advisory()
    return context_only("PreToolUse", ADVISORY)
