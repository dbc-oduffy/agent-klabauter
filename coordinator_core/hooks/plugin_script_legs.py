"""hooks.plugin_leg_*: seven coordinator plugin hook scripts, answered through a plugin hook host.

Each op runs the plugin's own script, so matcher, verdict and text are the script's. Only
`guard-python-syntax-on-write` passes through the engine's guard level: the plugin's write runner drops
that script's refusal unsaid, and `deny_registry.ADVISORY_BY_RULING` makes it advice. A guard-lane leg whose
host gives no answer starts its script directly; if that gives none either, or an effect-lane host
gives none, the leg is an allow that says so (`script_leg_miss`).
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from fnmatch import fnmatchcase
from typing import Any, Mapping

from coordinator_core import request_cwd
from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.hooks import _preuse_phases
from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES, LegRule
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session.caller_env import carried_caller_env
from coordinator_core.telemetry import op_row_fields
from coordinator_core.warm import foreign_hook_host
from coordinator_core.warm.caller_context import resolve_caller_context
from coordinator_core.win_portability import no_console_creationflags

GENERATES: list = []

_GUARD_LANE = "guard"
_EFFECT_LANE = "effect"
_ROUTE_LEG = "postuse-sendmessage-unimatrix-route"
_POLL_SECS = 0.02
#: A guard's host has this long; the rest of the hook deadline is for the direct start.
_GUARD_HOST_SECS = 2.5
#: Kept back from the hook deadline so a direct start's answer still leaves in time.
_DIRECT_REPLY_SECS = 0.3
#: The plugin runs these two with `--no-rewrite`.
_NO_REWRITE = frozenset({"guard-runaway-spawn", "guard-family-stage-prompt-preamble"})

_PYTHON_SYNTAX = "guard-python-syntax-on-write"

SCRIPT_LEGS: Mapping[str, tuple[str, str, float]] = {
    "hooks.plugin_leg_guard_runaway_spawn": ("guard-runaway-spawn", _GUARD_LANE, 5.0),
    "hooks.plugin_leg_guard_family_stage_prompt_preamble": (
        "guard-family-stage-prompt-preamble", _GUARD_LANE, 5.0),
    "hooks.plugin_leg_preuse_write_dispatch": ("preuse-write-dispatch", _GUARD_LANE, 10.0),
    "hooks.plugin_leg_pretooluse_config_abs_path_guard": (
        "pretooluse-config-abs-path-guard", _GUARD_LANE, 5.0),
    "hooks.plugin_leg_postuse_sendmessage_unimatrix_route": (_ROUTE_LEG, _EFFECT_LANE, 45.0),
    "hooks.plugin_leg_postuse_split_readme_autosync": (
        "postuse-split-readme-autosync", _EFFECT_LANE, 10.0),
    # Advice: a host that gives no answer costs no direct start.
    "hooks.plugin_leg_guard_python_syntax_on_write": (_PYTHON_SYNTAX, _EFFECT_LANE, _GUARD_HOST_SECS),
}

#: `PRODUCTION_LEG_RULES` holds the plugin's own registrations; this leg is the engine's alone.
_RULES = (
    *PRODUCTION_LEG_RULES,
    LegRule(_PYTHON_SYNTAX, "PreToolUse", "Write|Edit|MultiEdit", "file_path", "coordinator/&.py", ""),
)

_IN_PROGRESS = (
    "[unimatrix] The hook that forwards this SendMessage is still running: the forward is in "
    "progress and its verdict is not known yet. Do not resend the message before checking for a reply."
)


def _contains(text: str, needles: str) -> bool:
    lowered = text.lower()
    return any(all(part.lower() in lowered for part in alt.split("&")) for alt in needles.split("|"))


def _listed(names: str, name: str) -> bool:
    return any(
        fnmatchcase(name.lower(), item.lower()) if "*" in item else item == name
        for item in names.split("|")
    )


def _posix(text: str) -> str:
    text = text.replace("\\", "/")
    while "//" in text or "/./" in text:
        text = text.replace("//", "/").replace("/./", "/")
    return text


def _text_matches(field: str, text: str, needles: str) -> bool:
    if field == "tool_input" and "\\u00" in text:
        return True
    stripped = text.translate({ord(c): None for c in "\"'\\`^\n\r"})
    for variant in (text, stripped):
        if field == "command" and _contains(variant, "-enc|base64"):
            return True
        if _contains(variant, needles):
            return True
    return field == "file_path" and _contains(_posix(text), needles)


def could_act(leg: str, event: dict) -> bool:
    """Whether a `_RULES` row of `leg` admits `event`. A field the row reads that the
    payload does not carry as expected admits it; `probe` is ignored."""
    name, tool = str(event.get("hook_event_name") or ""), str(event.get("tool_name") or "")
    for rule in _RULES:
        if not (fnmatchcase(leg, rule.leg) and _listed(rule.events, name) and _listed(rule.tools, tool)):
            continue
        if not rule.field:
            return True
        tool_input = event.get("tool_input")
        if not isinstance(tool_input, dict):
            return True
        if rule.field == "tool_input":
            text: Any = json.dumps(tool_input, ensure_ascii=False, separators=(",", ":"))
        else:
            text = tool_input.get(rule.field)
        if not isinstance(text, str) or _text_matches(rule.field, text, rule.needles):
            return True
    return False


def _sent_env(payload: dict) -> dict:
    """The non-empty strings the caller sent: with the request, overlaid with the payload's `env`."""
    sent = payload.get("env")
    both = {**carried_caller_env(), **(sent if isinstance(sent, dict) else {})}
    return {k: v for k, v in both.items() if isinstance(v, str) and v}


def caller_env(payload: dict) -> dict:
    """A script's environment: this process's without `PYTHON*`, overlaid with what the caller sent."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    env.update(_sent_env(payload))
    return env


def _plugin_root(payload: dict) -> str:
    """The caller's own plugin root; the engine's only when the caller sent none."""
    return _sent_env(payload).get("CLAUDE_PLUGIN_ROOT") or resolve_caller_context(payload).plugin_root or ""


def _script_path(plugin_root: str, leg: str) -> str:
    return os.path.join(plugin_root, "hooks", "scripts", f"{leg}.py")


def start_lanes(payload: dict) -> bool:
    """Start both lanes' hosts for the coordinator plugin root, without waiting. True if one started."""
    root = _plugin_root(payload)
    if not root:
        return False
    env = {**caller_env(payload), "CLAUDE_PLUGIN_ROOT": root}
    started = False
    for lane in (_GUARD_LANE, _EFFECT_LANE):
        scripts = [_script_path(root, leg) for leg, own, _ in SCRIPT_LEGS.values() if own == lane]
        scripts = [s for s in scripts if os.path.isfile(s)]
        if not scripts:
            continue
        try:
            started = foreign_hook_host.start_host(root, None, env, scripts, lane=lane) or started
        except Exception as exc:  # noqa: BLE001 -- one lane's host never blocks the other's
            print(f"[plugin_script_legs] no {lane} host: {type(exc).__name__}", file=sys.stderr)
    return started


class _Unanswered(dict):
    """An empty answer standing for a script that ran late or crashed; `event_dispatch` tells it for a guard."""

    unanswered = True


def _miss(leg: str, state: str) -> dict:
    print(f"[plugin_script_legs] {leg}: no answer ({state}); allowed", file=sys.stderr)
    op_row_fields.attach(script_leg_miss=f"{leg}:{state}")
    return no_advisory() if state == "no_script" else _Unanswered()


def _hosted(leg: str, lane: str, timeout: float, root: str, script: str, stdin: bytes, env: dict,
            cwd: str) -> "foreign_hook_host.Answer":
    """The host's answer; a guard's host has `_GUARD_HOST_SECS`, another the hook deadline."""
    begun = time.monotonic()
    ticket = secrets.token_hex(16)
    try:
        answer = foreign_hook_host.submit(
            root, None, script, (), stdin, env, cwd, timeout, ticket,
            lane=lane, no_direct=True, abandon=timeout if leg == _ROUTE_LEG else None,
        )
    except Exception as exc:  # noqa: BLE001 -- the caller says so or starts the script
        return foreign_hook_host.Answer(type(exc).__name__)
    if answer.started_host:
        op_row_fields.attach(started_host=True)
    end = time.monotonic() + min(timeout, _preuse_phases._door_deadline_s())
    if lane == _GUARD_LANE:
        end = min(end, begun + _GUARD_HOST_SECS)
    try:
        while answer.state == "running" and time.monotonic() < end and not _preuse_phases.past_deadline():
            time.sleep(_POLL_SECS)
            answer = foreign_hook_host.result(root, ticket, lane=lane)
    except Exception as exc:  # noqa: BLE001 -- the script may have run
        print(f"[plugin_script_legs] {leg}: {type(exc).__name__}", file=sys.stderr)
        return foreign_hook_host.Answer("lost")
    return answer


def _direct(script: str, stdin: bytes, env: dict, cwd: str, timeout: float) -> "foreign_hook_host.Answer":
    """Run the script in its own interpreter, as the plugin's row does, within the hook deadline."""
    exe = foreign_hook_host._interpreter(None, env, cwd)
    if exe is None:
        return foreign_hook_host.Answer("no_interpreter")
    left = min(timeout, _preuse_phases._wait_budget_s() - _DIRECT_REPLY_SECS)
    if left <= 0:
        return foreign_hook_host.Answer("no_time")
    try:
        ran = subprocess.run(
            [exe, script], input=stdin, capture_output=True, env=env, cwd=cwd, timeout=left,
            **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return foreign_hook_host.Answer("direct_timeout")
    except OSError:
        return foreign_hook_host.Answer("direct_failed")
    return foreign_hook_host.Answer("done", ran.returncode, ran.stdout, ran.stderr)


def run_script_leg(op: str, event: dict) -> dict:
    """Contract: `event` is the flat hook payload; returns the script's own stdout object, without
    `updatedInput` for a `_NO_REWRITE` leg, else `no_advisory()` when the leg's rule rejects the
    payload, the script is silent or nothing answers. A guard its host does not answer is started
    directly (`script_leg_<leg>` = `direct:<host state>`). A forward still running at the hook
    deadline answers an in-progress context line."""
    leg, lane, timeout = SCRIPT_LEGS[op]
    if not could_act(leg, event):
        return no_advisory()
    root = _plugin_root(event)
    script = _script_path(root, leg) if root else ""
    if not script or not os.path.isfile(script):
        return _miss(leg, "no_script")
    sent_cwd = event.get("cwd")
    cwd = request_cwd.or_bound(sent_cwd if isinstance(sent_cwd, str) else None) or request_cwd.current()
    env = {**caller_env(event), "CLAUDE_PLUGIN_ROOT": root}
    stdin = json.dumps({k: v for k, v in event.items() if k != "env"}).encode("utf-8")
    answer = _hosted(leg, lane, timeout, root, script, stdin, env, cwd)
    said = answer.state
    if lane == _GUARD_LANE and said != "done":
        said = f"direct:{said}"
        answer = _direct(script, stdin, env, cwd, timeout)
    op_row_fields.attach(**{f"script_leg_{leg.replace('-', '_')}": said})
    return _shaped(leg, event, answer)


def _without_rewrite(out: dict) -> dict:
    specific = out.get("hookSpecificOutput")
    if not isinstance(specific, dict) or "updatedInput" not in specific:
        return out
    kept = {k: v for k, v in specific.items() if k != "updatedInput"}
    rest = {k: v for k, v in out.items() if k != "hookSpecificOutput"}
    return {**rest, "hookSpecificOutput": kept} if set(kept) - {"hookEventName"} else rest


def _shaped(leg: str, event: dict, answer: "foreign_hook_host.Answer") -> dict:
    if answer.state == "running" and leg == _ROUTE_LEG:
        return context_only(str(event.get("hook_event_name") or "PostToolUse"), _IN_PROGRESS)
    if answer.state != "done":
        return _miss(leg, answer.state)
    if answer.stderr:
        sys.stderr.write(answer.stderr.decode("utf-8", "replace"))
    text = answer.stdout.decode("utf-8", "replace").strip()
    if text:
        try:
            out = json.loads(text)
        except ValueError:
            return _miss(leg, "bad_output")
        if not isinstance(out, dict):
            return _miss(leg, "bad_output")
        return _without_rewrite(out) if leg in _NO_REWRITE else out
    if answer.code:
        return _miss(leg, f"exit_{answer.code}")
    return no_advisory()


@register_op("hooks.plugin_leg_guard_runaway_spawn")
def _runaway_spawn(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_guard_runaway_spawn", payload)


@register_op("hooks.plugin_leg_guard_family_stage_prompt_preamble")
def _family_stage(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_guard_family_stage_prompt_preamble", payload)


@register_op("hooks.plugin_leg_preuse_write_dispatch")
def _write_dispatch(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_preuse_write_dispatch", payload)


@register_op("hooks.plugin_leg_pretooluse_config_abs_path_guard")
def _config_abs_path(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_pretooluse_config_abs_path_guard", payload)


@register_op("hooks.plugin_leg_postuse_sendmessage_unimatrix_route")
def _sendmessage_route(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_postuse_sendmessage_unimatrix_route", payload)


@register_op("hooks.plugin_leg_postuse_split_readme_autosync")
def _split_readme(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    return run_script_leg("hooks.plugin_leg_postuse_split_readme_autosync", payload)


@register_op("hooks.plugin_leg_guard_python_syntax_on_write")
def _python_syntax(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    said = run_script_leg("hooks.plugin_leg_guard_python_syntax_on_write", payload)
    reason = str((said.get("hookSpecificOutput") or {}).get("permissionDecisionReason") or "")
    return apply_guard_level(
        _PYTHON_SYNTAX, said, risk=reason.replace(", so it cannot land", "") or None,
        session_id=str(payload.get("session_id") or ""), cwd=payload.get("cwd"),
    ) or no_advisory()
