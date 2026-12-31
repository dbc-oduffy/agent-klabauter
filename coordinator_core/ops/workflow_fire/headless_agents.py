"""Run a Workflow agent through a native CLI, without a Claude Workflow harness.

The Codex launcher and subscription guard are shared with codex_runner. Workflow
model names are vendor hints: Claude tier names never become Codex model IDs;
Codex uses its configured native default unless ``codexModel`` is explicit.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import jsonschema

from coordinator_core import tenant_priority
from coordinator_core.session import worker_pointers
from coordinator_core._settings_home import settings_home, settings_home_child_env
from coordinator_core.ambient_tool_path import augmented_path
from coordinator_core.agent_pipe.contract import PAYMENT_PATTERN as _PAYMENT_PATTERN
from coordinator_core.agent_pipe.start_context import reduction
from coordinator_core.codex_runner.codex_spawn_env import (
    projection_receipt, shape_codex_child, writeback_codex_auth)
from coordinator_core.codex_runner import transcript_record
from coordinator_core.codex_runner.resolve import codex_family_stage_argv, preflight_auth, resolve_codex
from coordinator_core.codex_runner.sandbox_preflight import SandboxSetupRefused
from coordinator_core.codex_runner.review import _unattended_env
from coordinator_core.bash_guards import _heavy_command_class as capacity
from coordinator_core.group_em import admission_post, slot_grant, slot_wait
from coordinator_core.ops.dispatch_emit import code_lookup, repo_gate_env
from coordinator_core.ops.workflow_fire.rag_tools import (
    CLAUDE_WORKER_RAG_TOOLS, CLAUDE_WORKER_SPLIT_TOOLS, RAG_DENY_RULES, WITHHELD, repo_opts_out)
from coordinator_core.ops.workflow_fire.receipt import carry_fire_token
from coordinator_core.ops.workflow_fire.worker_mcp_config import WorkerMcpConfigRefused, served_tools, servers_for
from coordinator_core.ops.workflow_fire.worker_preamble import with_worker_preamble
from coordinator_core.ops.workflow_fire.worker_scope import resolve_worker_scope

DEFAULT_AGENT_PEAK_GIB = 1.0


# external-constraint: PowerShell's permission check refuses a compound command unless every part is granted,
# and a headless worker cannot answer that prompt; each `coordinator-invoke` call must be one simple command.
WINDOWS_PROMPT_PREFIX = (
    'Native execution platform: Windows. Run supplied commands with PowerShell. '
    'Run every coordinator-invoke op as one simple command that begins with the launcher as the brief writes it (the bare word coordinator-invoke or its absolute path): '
    'no call operator &, no quoted launcher path, no pipeline, no ; or && chain, no variable assignment or '
    'subexpression before or after it. Put a JSON payload in a file first and pass it with --params-file. '
    'For any other quoted executable use the PowerShell call operator &, followed by the quoted path. '
    'Do not wrap a command in cmd.exe /c, use POSIX parameter expansion, or add literal backslash-escaped quotes. '
    'Use Python or native PowerShell for file operations. Preserve all operation arguments and JSON payloads.\n\n'
)


def _claude_rag_grant(prompt: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(allowed, disallowed)` code-index grant for a claude worker given `prompt`.

    A marked prompt names every repo-reaching tool as disallowed: a permissive permission mode would
    otherwise let an ungranted one through. It also disallows the shell commands that run example-retrieval-repo.
    Its grant is empty on a box that serves only the servers example-retrieval-repo is split into.
    """
    if code_lookup.marked_commit(prompt) is None:
        return served_tools((*CLAUDE_WORKER_RAG_TOOLS, *CLAUDE_WORKER_SPLIT_TOOLS)), ()

    # invariant: no PreToolUse guard judges this route's arguments, so it grants only tools safe with any argument;
    # every reference-library tool needs its `source` judged.

    def qualified(names: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(f"mcp__project-rag__{name}" for name in names)

    engine_only = qualified(code_lookup.ENGINE_ONLY_TOOLS)
    return (tuple(tool for tool in served_tools((*engine_only, *CLAUDE_WORKER_SPLIT_TOOLS)) if tool in engine_only),
            qualified(code_lookup.REPO_REACHING_TOOLS) + code_lookup.SHELL_DENY_RULES)


def _host_os_name() -> str:
    return os.name


_EM_PERMISSION_MODES = ("bypassPermissions", "auto", "acceptEdits", "dontAsk")


def em_permission_mode(env: dict[str, str]) -> str | None:
    """The EM's approval default for a headless claude worker, or None to leave the CLI default.

    `COORDINATOR_PERMISSION_MODE` names it when the EM's launch exported one; absent that, an author
    (maker) box runs bypass. An unrecognised value is ignored rather than passed to the CLI.
    """
    named = (env.get("COORDINATOR_PERMISSION_MODE") or "").strip()
    if named:
        return named if named in _EM_PERMISSION_MODES else None
    from coordinator_core.machine_profile import machine_profile

    return "bypassPermissions" if machine_profile() == "author" else None


class AgentFailed(RuntimeError):
    """The worker failed, timed out, or returned data outside its schema."""


class AgentPolicyDenied(AgentFailed):
    """The backend's native harness refused a tool call; `denial` is {tool, command, decision}, verbatim."""

    def __init__(self, denial: dict[str, str]):
        self.denial = denial
        super().__init__(f"policy denial: tool={denial['tool']} command={denial['command']} "
                         f"decision={denial['decision']}")


class AgentBackendExhausted(AgentFailed):
    """The worker died on a backend credit or auth failure; `reason` is in backend_preflight.REASONS and `backend` names the family."""

    def __init__(self, backend: str, reason: str, detail: str) -> None:
        self.backend = backend
        self.reason = reason
        super().__init__(f"{backend} {reason}: {detail}")


_EXHAUSTION_TAIL_BYTES = 65536

# A bare 429 / rate limit / too-many-requests line is a transient throttle: it halts typed but never marks the family.
_CREDIT_EVIDENCE = re.compile(
    r"usage[ _-]?limit|quota|resource[ _-]?exhausted|out of credits|insufficient[ _-]credit|" + _PAYMENT_PATTERN,
    re.IGNORECASE,
)


def backend_exhaustion(artifact_dir: Path, backend: str) -> AgentBackendExhausted | None:
    """Typed error for a credit or auth marker in the bounded tail of the worker's stderr.txt / stdout.jsonl, else None.

    A credit_exhausted hit also marks `backend` unavailable so the next fire on that family is refused at preflight.
    """
    from coordinator_core.ops.dispatch_emit import family_availability
    from coordinator_core.ops.workflow_fire.backend_preflight import classify_backend_error

    if backend == "claude":
        return None
    for name in ("stderr.txt", "stdout.jsonl"):
        try:
            with open(artifact_dir / name, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - _EXHAUSTION_TAIL_BYTES))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            reason = classify_backend_error(backend, line)
            if not reason:
                continue
            matched = line.strip()[:500]
            if reason == "credit_exhausted" and _CREDIT_EVIDENCE.search(line):
                try:
                    family_availability.mark_unavailable(backend, matched)
                except OSError:
                    pass
            return AgentBackendExhausted(backend, reason, matched)
    return None


_DENIAL = re.compile(r"permission required: (?P<tool>\w+) `(?P<command>.*?)`? (?P<decision>was not run, as a headless "
                     r"run cannot ask for approval)", re.DOTALL)

#: Provider-stream interruption (vibe CLI stderr: "Mistral stream error (1110): The model
#: stream was interrupted before it completed") is transient: the stage's work is recoverable
#: by respawning the same worker. Two provider blips in one night killed the split-lifecycle
#: ask twice before any code ran (fires 5b7a42c3, 02230946), so the respawn is bounded and
#: the prior attempt's evidence is kept beside the current one.
_PROVIDER_STREAM_RETRIES = 2
_PROVIDER_STREAM_ERR = re.compile(
    r"stream error \(\d+\): The model stream was interrupted before it completed")

#: The vibe harness denial, printed to the child's stderr per refused tool call
#: (probe 021b24c8, agent 18: the commit leg's reads were refused and the reply
#: prose quoted them, misread as a schema failure without this pattern).
_VIBE_DENIAL = re.compile(r"Tool call denied: (?P<tool>[\w.]+) \((?P<decision>[^)]*)\)")


#: A headless Claude worker streams one JSON event per line (`--verbose` is required with `-p`), so its tool calls are countable.
_CLAUDE_STREAM = ("--output-format", "stream-json", "--verbose")


def _claude_envelope(text: str) -> dict:
    """The closing `result` event of a Claude worker's stream-json stdout, or the one JSON document a pre-stream worker wrote.

    Raises `ValueError` when neither is present."""
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return whole
    for line in reversed(text.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    raise ValueError("claude stdout carries no result event")


def policy_denial(artifact_dir: Path) -> dict[str, str] | None:
    """The last native permission denial in the agent's stderr.txt or stdout.jsonl, else None."""
    found = None
    for name in ("stderr.txt", "stdout.jsonl"):
        try:
            text = (artifact_dir / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for pattern, command in ((_DENIAL, None), (_VIBE_DENIAL, "")):
            for m in pattern.finditer(text):
                found = {"tool": m["tool"],
                         "command": m["command"] if command is None else command,
                         "decision": m["decision"]}
        if found:
            return found
    return None


def _codex_schema(schema: Any) -> Any:
    """Return the unchanged schema only when it already fits native strict output.

    Open maps and optional members are Workflow semantics, not adapter defaults.
    Never close a map or require an optional member just to satisfy the CLI.
    Unsupported schemas use prompt-constrained JSON and original local validation.
    """
    allowed = {"type", "properties", "required", "additionalProperties", "items",
               "enum", "const", "description", "title", "anyOf"}

    def supported(node: Any) -> bool:
        if not isinstance(node, dict) or not set(node).issubset(allowed):
            return False
        types = node.get("type")
        types = set(types) if isinstance(types, list) else {types} if isinstance(types, str) else set()
        if "object" in types or "properties" in node:
            properties = node.get("properties")
            if not isinstance(properties, dict) or node.get("additionalProperties") is not False:
                return False
            if set(node.get("required", [])) != set(properties):
                return False
            if not all(supported(value) for value in properties.values()):
                return False
        if "array" in types and ("items" not in node or not supported(node["items"])):
            return False
        if "anyOf" in node:
            alternatives = node["anyOf"]
            if not isinstance(alternatives, list) or not alternatives or not all(map(supported, alternatives)):
                return False
        elif not types:
            return False
        return True

    return schema if isinstance(schema, dict) and schema.get("type") == "object" and supported(schema) else None


def _admits_null(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    declared = node.get("type")
    if declared == "null" or (isinstance(declared, list) and "null" in declared):
        return True
    return any(_admits_null(alt) for alt in node.get("anyOf", ()) if isinstance(node.get("anyOf"), list))


def unwrap_rpc_envelope(value: Any, schema: Any) -> Any:
    """Return the ``result`` of a JSON-RPC envelope Codex wrapped around its reply.

    Applies only when the schema itself has no ``jsonrpc`` member and the
    envelope carries nothing beyond jsonrpc/id/result (and a string note).
    A JSON-RPC ``error`` reply raises AgentFailed: it is a deterministic refusal, never re-asked of the model.
    """
    if not (isinstance(value, dict) and value.get("jsonrpc") == "2.0" and isinstance(schema, dict)):
        return value
    if "jsonrpc" in (schema.get("properties") or {}):
        return value
    error = value.get("error")
    if isinstance(error, dict) and "result" not in value:
        raise AgentFailed(f"worker replied with a JSON-RPC error: {error.get('code')}: {error.get('message')}")
    keys = set(value)
    if keys - {"jsonrpc", "id", "result", "note"} or "result" not in keys or "id" not in keys:
        return value
    if "note" in value and not isinstance(value["note"], str):
        return value
    return value["result"]


def fill_omitted_nullable(value: Any, schema: Any) -> Any:
    """Return value with omitted required null-admitting properties set to null, and an
    explicit null on an OPTIONAL property that admits no null treated as omitted.

    Codex may omit a nullable member that strict mode forced into ``required``; a
    mistral scout may emit ``"probe_signal": null`` on an optional enum member (fire
    7cf95fe8) -- both are the model leaving the field out, never a validation failure.
    Only those cases are normalised; every other violation (a wrong-typed non-null
    value, a null on a required non-null-admitting member) still fails validation.
    An object carrying none of the schema's members is the wrong shape, not a
    reply with every member omitted, so it is left to fail.
    """
    if isinstance(value, dict) and isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict) and (not properties or set(value) & set(properties)):
            value = dict(value)
            for name, sub in properties.items():
                if name in value:
                    if (value[name] is None and name not in schema.get("required", ())
                            and not _admits_null(sub)):
                        del value[name]
                    else:
                        value[name] = fill_omitted_nullable(value[name], sub)
                elif name in schema.get("required", ()) and _admits_null(sub):
                    value[name] = None
    elif isinstance(value, list) and isinstance(schema, dict) and isinstance(schema.get("items"), dict):
        value = [fill_omitted_nullable(item, schema["items"]) for item in value]
    return value


def clamp_max_length(value: Any, schema: Any, *, _fallback_anchor: str = "") -> Any:
    """Normalize return-tldr shape quirks and clamp strings/collections to schema bounds.

    Non-structured family backends (agy, mistral, grok, muse) have no constrained
    JSON-schema decoding: plan-author commonly emits plan-frontmatter string items
    in `tldr.decisions` (instead of `{item, anchor}` objects), >5 decisions, or
    300+ character decision prose (fires 554b79/fe2a19a5, ca61ef, d40c3159).
    Coerces string/aliased `{item, anchor}` items using the enclosing sidecar/plan
    path as fallback anchor, slices arrays/objects with `maxItems`/`maxProperties`,
    and truncates over-long strings to `maxLength`. A tally (integer, minimum 0) given as "none" is 0.
    """
    if isinstance(value, dict) and isinstance(schema, dict):
        anchor = _fallback_anchor
        for key in ("sidecar", "sidecarPath", "sidecar_path", "planPath", "plan_rel"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                anchor = candidate
                break
        properties = schema.get("properties")
        if isinstance(properties, dict):
            value = dict(value)
            if set(properties) == {"item", "anchor"} and schema.get("additionalProperties") is False:
                item_val = value.get("item")
                if not isinstance(item_val, str):
                    for alias in ("decision", "summary", "choice", "text", "title", "note"):
                        if isinstance(value.get(alias), str):
                            item_val = value[alias]
                            break
                anchor_val = value.get("anchor")
                if not isinstance(anchor_val, str):
                    for alias in ("path", "file", "ref", "source"):
                        if isinstance(value.get(alias), str):
                            anchor_val = value[alias]
                            break
                    else:
                        anchor_val = anchor
                normalized: dict[str, Any] = {}
                if isinstance(item_val, str):
                    normalized["item"] = item_val
                elif "item" in value:
                    normalized["item"] = value["item"]
                if isinstance(anchor_val, str):
                    normalized["anchor"] = anchor_val
                elif "anchor" in value:
                    normalized["anchor"] = value["anchor"]
                value = normalized
            for name, sub in properties.items():
                if name in value:
                    value[name] = clamp_max_length(value[name], sub, _fallback_anchor=anchor)
        elif isinstance(schema.get("additionalProperties"), dict):
            max_props = schema.get("maxProperties")
            items_iter = list(value.items())
            if isinstance(max_props, int) and 0 < max_props < len(items_iter):
                items_iter = items_iter[:max_props]
            value = {
                k: clamp_max_length(v, schema["additionalProperties"], _fallback_anchor=anchor)
                for k, v in items_iter
            }
        else:
            max_props = schema.get("maxProperties")
            if isinstance(max_props, int) and 0 < max_props < len(value):
                value = dict(list(value.items())[:max_props])
    elif isinstance(value, list) and isinstance(schema, dict):
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and 0 < max_items < len(value):
            value = value[:max_items]
        if isinstance(schema.get("items"), dict):
            value = [
                clamp_max_length(item, schema["items"], _fallback_anchor=_fallback_anchor)
                for item in value
            ]
    elif isinstance(value, str) and isinstance(schema, dict):
        props = schema.get("properties")
        req = set(schema.get("required") or ())
        if (
            schema.get("type") == "object"
            and isinstance(props, dict)
            and "item" in props
            and req <= {"item", "anchor"}
            and set(props) <= {"item", "anchor"}
        ):
            coerced: dict[str, Any] = {"item": value}
            if "anchor" in props:
                coerced["anchor"] = _fallback_anchor
            return clamp_max_length(coerced, schema, _fallback_anchor=_fallback_anchor)
        if schema.get("type") == "integer" and schema.get("minimum") == 0 and value.strip().lower() == "none":
            return 0  # a tally that starts at 0: "none" can only be none of them
        cap = schema.get("maxLength")
        if isinstance(cap, int) and 0 < cap < len(value):
            value = value[:cap - 3].rstrip() + "..." if cap >= 3 else value[:cap]
    return value


def _environment() -> dict[str, str]:
    # Do not inherit API-key opt-ins, parent session identity or Claude nesting.
    source = dict(os.environ)
    source.pop("CODEX_RUNNER_ALLOW_API_KEY", None)
    source.pop("OPENAI_API_KEY", None)
    source.pop("CODEX_API_KEY", None)
    env = _unattended_env(source, requested=False)
    # Only the headless-em-launch session holds the EM token; a worker child never does.
    env.pop("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", None)
    # Reach a live engine, never start one: warmth stays on (an inherited WARM=0
    # is dropped) while both autostart gates are pinned off.
    env.pop('COORDINATOR_WARM', None)
    env['COORDINATOR_WARM_LISTENER_AUTOSTART'] = '0'
    env['COORDINATOR_WARM_SERVER_AUTOSTART'] = '0'
    # Native operation doors validate this stamped build using their normal
    # bootstrap ladder; never silently dispatch back into another live clone.
    env['COORDINATOR_ENGINE_ROOT'] = str(Path(__file__).resolve().parents[3])
    # The native door ignores COORDINATOR_ENGINE_ROOT and ranks its own override above the installed
    # sidecar: unpinned, a worker's ops reach whichever engine the sidecar names, not the host's.
    env['COORDINATOR_DOOR_ENGINE_ROOT'] = env['COORDINATOR_ENGINE_ROOT']
    # Native tools/hooks need these Windows and coordinator runtime locations.
    for key in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "COMSPEC",
                "MACHINE_LOCAL_REGISTRY_DIR", "COORDINATOR_PERMISSION_MODE"):
        if source.get(key):
            env[key] = source[key]
    if source.get("COORDINATOR_SETTINGS_HOME"):
        env["COORDINATOR_SETTINGS_HOME"] = settings_home_child_env(
            {"COORDINATOR_SETTINGS_HOME": source["COORDINATOR_SETTINGS_HOME"]})["COORDINATOR_SETTINGS_HOME"]
    return env


def compose_launch_env(backend: str) -> dict[str, str]:
    """The child env `run_agent` hands `shape_codex_child` for `backend`, before any codex shaping: `_environment()` plus
    the provider and role stamps. The one composition both a launch and `codex.worker_root_readback` select the root on."""
    env = _environment()
    env['COORDINATOR_AGENT_PROVIDER'] = backend
    env['COORDINATOR_AGENT_ROLE'] = 'workflow-agent'
    return env


def _cleanup(function, *args, **kwargs) -> None:
    try:
        function(*args, **kwargs)
    except Exception:
        # Run every cleanup leg, preserving the worker's primary failure.
        pass


def _child_birth(pid: int) -> float | None:
    """Create time of a just-spawned child, or None when it cannot be read."""
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def _run_admitted(argv, prompt, *, env, repo_root, artifact_dir, backend,
                  options, parent_session_id, timeout_s, on_spawn, stdout, stderr) -> "subprocess.Popen":
    """Reserve checked memory for this worker until its actual child exits."""
    deadline = time.monotonic() + timeout_s

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise AgentFailed(f"{backend} agent timed out after {timeout_s}s (deadline exhausted during admission or execution)")
        return budget

    sid = parent_session_id if parent_session_id is not None else (
        os.environ.get("COORDINATOR_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    )
    if not isinstance(sid, str) or not sid.strip():
        raise AgentFailed("Workflow agent admission requires the real parent session ID")
    peak_mb = admission_post.valid_peak_mb(options.get("declaredPeakMb", DEFAULT_AGENT_PEAK_GIB * 1024))
    if not peak_mb:
        raise AgentFailed("declaredPeakMb must be a positive finite memory declaration")
    stable_key = f"{backend}-workflow"
    # Parallel broker threads have the same supervisor PID. A shared key would
    # let one sibling END release another's reservation, so reserve uniquely.
    key = f"{stable_key}-{uuid.uuid4().hex[:16]}"
    supervisor_pid = os.getpid()
    try:
        host = capacity._load_box_memory_host()
        measured = host.read_recorded_peak(host.admission_file(), stable_key)
        if measured is not None and (not math.isfinite(measured) or measured <= 0):
            raise ValueError("invalid recorded Workflow peak")
        default_peak = max(peak_mb / 1024, measured or 0)
        admitted = capacity.admit_before_spawn(
            key, default_peak, host=host, register_pid=supervisor_pid, session_id=sid,
            wait_kw={"timeout_s": min(remaining(), slot_wait.SLOT_WAIT_TIMEOUT_S)},
        )
    except Exception as exc:
        raise AgentFailed(f"Workflow memory admission unavailable: {type(exc).__name__}: {exc}") from exc
    if not admitted.admitted:
        _cleanup(capacity.release_spawn, key, supervisor_pid, host=host)
        raise AgentFailed(f"Workflow memory admission refused: {admitted.reason}")
    proc = None
    try:
        remaining()
        actual_peak_mb = admitted.peak_gib * 1024
        grant_record = None
        if actual_peak_mb > slot_wait.SLOT_THRESHOLD_MB:
            if not slot_grant.check_slot_grant(sid, key, peak_mb=actual_peak_mb)[0]:
                granted = slot_wait.request_and_wait(
                    sid, key, actual_peak_mb, timeout_s=min(remaining(), slot_wait.SLOT_WAIT_TIMEOUT_S)
                )
                if not granted.get("admitted"):
                    raise AgentFailed(f"Workflow slot admission refused: {granted.get('reason', 'unknown')}")
            # A grant can expire or cover less than the recorded memory peak.
            final_granted, grant_record = slot_grant.check_slot_grant(sid, key, peak_mb=actual_peak_mb)
            if not final_granted:
                raise AgentFailed("Workflow requires a live Group EM grant covering its recorded peak")
        (artifact_dir / "admission.json").write_text(json.dumps({
            "session_id": sid, "run": key, "stable_key": stable_key,
            "declared_peak_mb": actual_peak_mb, "supervisor_pid": supervisor_pid,
        }), encoding="utf-8")
        env.pop("COORDINATOR_SESSION_ID", None)
        env["COORDINATOR_PARENT_SESSION_ID"] = sid
        remaining()  # A late grant must never start work after its broker deadline.
        proc = subprocess.Popen(
            argv, cwd=repo_root, env=env, stdin=subprocess.PIPE,
            stdout=stdout, stderr=stderr, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            **tenant_priority.popen_kwargs(argv),
        )
        proc.birth_epoch = _child_birth(proc.pid)
        posted = admission_post.post("START", sid, pids=[proc.pid], run=key,
                                     declared_peak_mb=actual_peak_mb,
                                     slot_id=(grant_record or {}).get("slot_id"))
        admission_post.record_undelivered(artifact_dir, {"phase": "START", **posted})
        if on_spawn:
            on_spawn(proc.pid)
        proc.communicate(prompt.encode("utf-8"), timeout=remaining())
        return proc
    except BaseException:
        if proc is not None:
            _cleanup(proc.kill)
            _cleanup(proc.communicate)
        raise
    finally:
        if proc is not None:
            _cleanup(admission_post.post, "END", sid, pids=[proc.pid], run=key)
        _cleanup(capacity.release_spawn, key, supervisor_pid, host=host)


REDACTED = "[REDACTED]"

# A key ending in a credential word, then its separator and value; JSON-escaped text (`\"key\": \"v\"`) matches too.
# Plural `tokens` (usage counters) never matches: the credential word must close the key.
_CREDENTIAL_PAIR = re.compile(
    r"(?P<key>[A-Za-z0-9_.-]*(?:token|secret|password|passwd|credentials?|api[_-]?key))"
    r"(?P<kq>\\*\"?)(?P<sep>\s*[:=]\s*)(?P<vq>\\*\"?)(?P<val>[^\s\"\\,}\]]+)",
    re.IGNORECASE,
)
_LITERAL_FLOOR = 8
_NOT_A_VALUE = frozenset({"null", "true", "false", "none", REDACTED})


def redact_credentials(text: str) -> str:
    """Replace the value of every credential-keyed pair in `text`, then every verbatim repeat of a captured value."""
    captured: set[str] = set()

    def swap(match: re.Match) -> str:
        value = match["val"]
        if value.lower() in _NOT_A_VALUE or value.startswith(REDACTED):
            return match[0]
        captured.add(value)
        return f"{match['key']}{match['kq']}{match['sep']}{match['vq']}{REDACTED}"

    text = _CREDENTIAL_PAIR.sub(swap, text)
    for value in sorted((v for v in captured if len(v) >= _LITERAL_FLOOR), key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def _redact_capture(path: Path) -> None:
    """Rewrite a worker capture file with credential values redacted; a file that cannot be rewritten is removed."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    except OSError:
        _cleanup(path.unlink, missing_ok=True)
        return
    text = raw.decode("utf-8", errors="surrogateescape")
    cleaned = redact_credentials(text)
    if cleaned == text:
        return
    scratch = path.with_name(path.name + ".redacting")
    try:
        scratch.write_bytes(cleaned.encode("utf-8", errors="surrogateescape"))
        os.replace(scratch, path)
    except OSError:
        _cleanup(scratch.unlink, missing_ok=True)
        _cleanup(path.unlink, missing_ok=True)


def _owner_only(artifact_dir: Path) -> None:
    """Restrict the agent artifact dir (and an enclosing `agents` dir) to the owner on POSIX."""
    if os.name == "nt":
        return
    for directory in (artifact_dir, artifact_dir.parent if artifact_dir.parent.name == "agents" else None):
        if directory is not None:
            _cleanup(os.chmod, directory, 0o700)


_REFUSAL_KEYS = frozenset({"refused", "reason"})


def _refused_submit_outputs(stdout_path: Path) -> list[str]:
    """Output text of every refused ``engine_ask.submit`` command in a codex transcript."""
    refused: list[str] = []
    try:
        lines = stdout_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return refused
    for line in lines:
        try:
            item = json.loads(line).get("item")
        except (ValueError, AttributeError):
            continue
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        output = item.get("aggregated_output")
        if ("engine_ask.submit" in str(item.get("command", ""))
                and isinstance(output, str) and re.search(r'"refused"\s*:', output)):
            refused.append(output.strip())
    return refused


def _is_refusal_only(value: Any, refused: list[str]) -> bool:
    """True when the worker's final value is nothing but a refused submit's own output."""
    if isinstance(value, str):
        text = value.strip()
        if not text or text in refused:
            return True
        try:
            value = json.loads(text)
        except ValueError:
            return False
    if isinstance(value, dict):
        inner = value.get("result") if isinstance(value.get("result"), dict) else value
        return "refused" in inner and set(inner) <= _REFUSAL_KEYS and set(value) <= _REFUSAL_KEYS | {"jsonrpc", "id", "result"}
    return False


def _routed_agent_type(agent_type: str | None, prompt: str) -> str | None:
    """The type a call runs as: a blank or general-purpose type maps to the coordinator:lean-* type its prompt needs; None when none is on the roster."""
    if agent_type and agent_type != "general-purpose":
        return agent_type
    from coordinator_core.hooks.support.narrow_agent_type import reroute_target

    routed = reroute_target({"prompt": prompt, "subagent_type": "general-purpose"})
    return routed[0] if routed else agent_type


def _persona_body(path: Path) -> str:
    from coordinator_core.frontmatter.primitives import split_frontmatter

    text = path.read_text(encoding="utf-8")
    parts = split_frontmatter(text)
    return parts.body_with_leading_newline.removeprefix("\n") if parts else text


def _persona(agent_type: str | None) -> str:
    if not agent_type or agent_type == "general-purpose":
        return ""
    if not isinstance(agent_type, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*:[a-z0-9][a-z0-9-]*", agent_type):
        raise AgentFailed(f"unsupported agentType: {agent_type!r}")
    if not agent_type.startswith("coordinator:"):
        # A domain persona (e.g. game-dev:staff-game-dev) is an installed plugin agent, not a content-root one.
        from coordinator_core.hooks.block_unenumerated_agent_type import plugin_agent_model

        _, found = plugin_agent_model(agent_type)
        if found is not None and found.is_file():
            return _persona_body(found)
        raise AgentFailed(f"agent definition missing: {agent_type}")
    from coordinator_core.content_root import read_content_root

    root_value = read_content_root()
    if not root_value:
        raise AgentFailed(f"content root unresolved for {agent_type}")
    root = Path(root_value)
    basename = agent_type.split(":", 1)[1] + ".md"
    for path in (root / "coordinator" / "agents" / basename, root / "agents" / basename):
        if path.is_file():
            return _persona_body(path)
    raise AgentFailed(f"agent definition missing: {agent_type}")


def _persona_source(agent_type: str | None) -> str:
    """`source <path>, version <v>` for an installed plugin persona; empty for a content-root or absent one."""
    from coordinator_core.hooks.block_unenumerated_agent_type import persona_source_label

    return persona_source_label(agent_type)


_REASK_REPLY_LIMIT = 20000


def _reask_unparsable(exc, last, prompt, options, schema, repo_root, artifact_dir, backend, timeout_s,
                      on_spawn, parent_session_id, content_root=None) -> Any:
    """One bounded repair re-ask for a reply that is not JSON or not schema-valid; a second failure raises, never loops."""
    try:
        text = last.read_text(encoding="utf-8")
    except OSError:
        text = ""
    failure = AgentFailed(f"{backend} returned no schema-valid result: {exc}")
    if not text or len(text) > _REASK_REPLY_LIMIT:
        raise failure from exc
    if isinstance(exc, jsonschema.ValidationError):
        repair = (
            "The following reply is valid JSON but fails the required JSON Schema. Do not run any tools or "
            "repeat the operation. Return the complete corrected reply, conforming to the schema, as one raw "
            "JSON value; keep every correct member and add or fix only what the validation error names.\n"
            + json.dumps({"validation_error": exc.message[:400],
                          "path": "/".join(str(p) for p in exc.absolute_path) or "(root)",
                          "reply": text}, ensure_ascii=False)
        )
    else:
        repair = (
            "Repair JSON syntax in the following data. Do not run any tools or repeat the operation. "
            "Return the complete original reply with only JSON punctuation or whitespace repaired.\n"
            + json.dumps({"diagnostic": str(exc)[:400], "reply": text}, ensure_ascii=False)
        )
    try:
        return run_agent(repair, {k: v for k, v in options.items() if k not in ("agentType", "chunkKey")}, repo_root=repo_root,
                         artifact_dir=Path(artifact_dir) / "reply-reask", backend=backend, timeout_s=timeout_s,
                         on_spawn=on_spawn, parent_session_id=parent_session_id, content_root=content_root, _reask=True)
    except AgentFailed as second:
        raise AgentFailed(f"{failure} (one repair re-ask also failed: {second})") from exc


def _muse_text(stdout_path: Path) -> str:
    """Final reply text from a muse receipt: the `run.terminal.completed` payload's text."""
    terminal = None
    for line in stdout_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and str(event.get("payload_type", "")).startswith("run.terminal."):
            terminal = event
    if terminal is None:
        raise ValueError("muse emitted no terminal event")
    if terminal["payload_type"] != "run.terminal.completed":
        payload = terminal.get("payload") if isinstance(terminal.get("payload"), dict) else {}
        raise ValueError(f"muse ended {terminal['payload_type']}: {payload.get('reason')}")
    payload = terminal.get("payload")
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("muse completed with no reply text")
    return text


def _first_json_value(text: str, *, strict: bool = True, trailing_prose_only: bool = False) -> Any:
    """Decode the leading JSON value, optionally requiring a letter to start any suffix."""
    try:
        return json.loads(text, strict=strict)
    except json.JSONDecodeError as exc:
        if trailing_prose_only and exc.msg == "Extra data" and not text[exc.pos].isalpha():
            raise
        # First-candidate decode from the first "{": zai-glm workers open the
        # reply with narration and end with the JSON verdict ("Sidecar written...
        # Final result:\n\n{...}" burned fire 7045dfa0, plan-prep-gate agent 4);
        # the JSON-leading and trailing-prose shapes still parse. Only the FIRST
        # candidate is tried -- walking further would rescue a schema-passing
        # inner object out of a genuinely malformed reply (the shape live fire
        # 53662a32 reasks on), so a candidate that fails to decode raises the
        # original error and the repair re-ask keeps its shape.
        stripped = text.lstrip()
        start = stripped.find("{")
        if start != -1:
            try:
                return json.JSONDecoder(strict=strict).raw_decode(stripped, start)[0]
            except ValueError:
                pass
        raise


def run_agent(
    prompt: str,
    options: dict[str, Any] | None,
    *,
    repo_root: Path,
    artifact_dir: Path,
    backend: str = "codex",
    timeout_s: float = 3600,
    on_spawn: Callable[[int], None] | None = None,
    parent_session_id: str | None = None,
    content_root: str | None = None,
    _reask: bool = False,
) -> Any:
    """Return the schema-validated agent value; persist stdout/stderr and result.

    `content_root` is the fire's pinned plugin content root; a codex worker projects it as `plugin_root`
    (None keeps the judged ladder).

    The caller gives each parallel agent its own artifact directory. This call
    blocks only its worker thread. Failure raises AgentFailed; it never becomes
    a success-shaped value that a Workflow could mistake for completed work.
    """
    options = {} if options is None else options
    if not isinstance(prompt, str) or not isinstance(options, dict):
        raise AgentFailed("agent requires a string prompt and object options")
    if timeout_s <= 0 or timeout_s > 86400:
        raise AgentFailed("agent timeout must be within (0, 86400] seconds")
    repo_root = Path(repo_root).resolve()
    if not repo_root.is_dir():
        raise AgentFailed(f"agent cwd does not exist: {repo_root}")
    schema = options.get("schema")
    if schema is not None:
        try:
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except (jsonschema.SchemaError, TypeError, AttributeError) as exc:
            raise AgentFailed(f"invalid agent schema: {exc}") from exc
    agent_type = _routed_agent_type(options.get("agentType"), prompt)
    persona = _persona(agent_type)
    source = _persona_source(agent_type) if persona else ""
    header = f"{agent_type}; {source}" if source else f"{agent_type}"
    full_prompt = (f"Agent definition ({header}):\n{persona}\n\n" if persona else "") + prompt
    if _host_os_name() == 'nt':
        full_prompt = WINDOWS_PROMPT_PREFIX + full_prompt
    repo_gate_env.clear_cache()
    full_prompt = with_worker_preamble(backend, full_prompt, repo_root=repo_root)
    if backend == "grok" and _host_os_name() != "nt":
        from coordinator_core._settings_home import settings_home
        from coordinator_core.ops.dispatch_emit.invoke_form import GROK, render_invoke_for_shell

        # Grok allow rules do not expand ${COORDINATOR_SETTINGS_HOME:-$HOME/...}.
        full_prompt = render_invoke_for_shell(full_prompt, GROK, bin_dir=settings_home() / "bin")
    elif backend == "claude":
        from coordinator_core._settings_home import settings_home
        from coordinator_core.ops.dispatch_emit.invoke_form import CLAUDE, render_invoke_for_shell

        # external-constraint: Claude Code's permission check refuses `${...}` expansion in a command.
        full_prompt = render_invoke_for_shell(full_prompt, CLAUDE, bin_dir=settings_home() / "bin")
    native_schema = _codex_schema(schema) if schema is not None else None
    if backend == "muse" and schema is not None:
        full_prompt += (
            "\n\nYour final response must be exactly one raw JSON value, with no Markdown fences or commentary. "
            "It must satisfy this exact JSON Schema. Preserve dynamic mapping entries and optional/nullable "
            "field semantics; do not replace argument objects with empty objects:\n"
            + json.dumps(schema, ensure_ascii=False)
        )
    if backend == "codex" and schema is not None and native_schema is None:
        full_prompt += (
            "\n\nYour final response must be exactly one raw JSON value, with no Markdown fences or commentary. "
            "It must satisfy this exact JSON Schema. Preserve dynamic mapping entries and optional/nullable "
            "field semantics; do not replace argument objects with empty objects:\n"
            + json.dumps(schema, ensure_ascii=False)
        )
    artifact_dir = Path(artifact_dir).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _owner_only(artifact_dir)
    (artifact_dir / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    env = compose_launch_env(backend)
    last = artifact_dir / "last.txt"
    # A reused directory must not let stale successful output mask a failure.
    last.unlink(missing_ok=True)
    launch_projection: list = []
    scope_advisory = ""
    if backend == "codex":
        preflight_auth(env=env, requested=False)
        argv = codex_family_stage_argv(
            resolve_codex(env=env), "--ephemeral", "-o", str(last), *reduction("codex", "code"))
        if schema is not None:
            schema_path = artifact_dir / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            if native_schema is not None:
                argv += ["--output-schema", str(schema_path)]
        model = options.get("codexModel")
        if model is not None:
            if not isinstance(model, str) or not model.strip():
                raise AgentFailed("codexModel must be a non-empty native model ID")
            argv += ["--model", model]
        carry_fire_token(env)
        argv += ["-"]
        try:
            shape_codex_child(env, writable_root=repo_root, projection_out=launch_projection,
                              plugin_root=Path(content_root) if content_root else None)
        except SandboxSetupRefused as exc:
            raise AgentFailed(str(exc)) from exc
    elif backend == "claude":
        # trap: the plugin's hooks name `hook-run` bare; without this directory the worker runs unguarded, silently.
        env["PATH"] = augmented_path(env, candidates=[str(settings_home() / "bin")])
        executable = shutil.which("claude", path=env["PATH"])
        if not executable:
            raise AgentFailed("claude executable unavailable")
        for key in ("USER", "LOGNAME"):
            if key not in env and os.environ.get(key):
                env[key] = os.environ[key]
        withheld = repo_opts_out(repo_root)
        allowed, disallowed = (), ()
        if not withheld and options.get("mcpServers") != []:
            allowed, disallowed = _claude_rag_grant(prompt)
        if not allowed:
            # external-constraint: strict mode with no config loads no server.
            marked = code_lookup.marked_commit(prompt) is not None
            denied = RAG_DENY_RULES if withheld else code_lookup.SHELL_DENY_RULES if marked else ()
            argv = [executable, "-p", *_CLAUDE_STREAM,
                    *(("--disallowedTools", *denied) if denied else ()), "--strict-mcp-config"]
        else:
            try:
                mcp_config = servers_for(allowed, artifact_dir)
            except WorkerMcpConfigRefused as exc:
                raise AgentFailed(str(exc)) from exc
            argv = [executable, "-p", *_CLAUDE_STREAM, "--allowedTools", *allowed,
                    *(("--disallowedTools", *disallowed) if disallowed else ()),
                    "--strict-mcp-config", "--mcp-config", str(mcp_config)]
        lane_tools = options.get("tools")
        if lane_tools:
            if not isinstance(lane_tools, (list, tuple)) or not all(isinstance(t, str) and t for t in lane_tools):
                raise AgentFailed("agent tools must be a list of non-empty tool names")
            argv += ["--tools", ",".join(lane_tools)]
        if options.get("workerScope"):
            scope = resolve_worker_scope()
            argv += scope.argv
            env.update(scope.env)
            scope_advisory = scope.advisory
        mode = em_permission_mode(env)
        if mode:
            argv += ["--permission-mode", mode]
        elif _host_os_name() == "nt":
            raise AgentFailed(
                "headless claude worker on Windows has no approval grant: set COORDINATOR_PERMISSION_MODE "
                f"to one of {', '.join(_EM_PERMISSION_MODES)} or use the native Workflow route")
        if schema is not None:
            argv += ["--json-schema", json.dumps(schema)]
        if options.get("model"):
            argv += ["--model", str(options["model"])]
    elif backend == "muse":
        if repo_opts_out(repo_root):
            raise AgentFailed(f"{WITHHELD} and muse has no switch for it; "
                              "use another backend")
        # Lazy import: codex_runner.workflow imports helpers from this module, so a top-level
        # import would be circular. Reuse its muse argv/model/effort builders, never copy them.
        from coordinator_core.codex_runner import workflow as _workflow

        argv = _workflow._family_argv(
            "muse", artifact_dir, agent_type,
            _workflow._mapped_model("muse", options), _workflow._muse_effort(options))
    else:
        raise AgentFailed(f"unknown agent backend: {backend}")
    env[transcript_record.INDEX_ENV] = str(transcript_record.index_path(artifact_dir))
    try:
        attempt = 0
        attempts: list[dict[str, Any]] = []
        while True:
            try:
                with (artifact_dir / "stdout.jsonl").open("wb") as out, (artifact_dir / "stderr.txt").open("wb") as err:
                    proc = _run_admitted(
                        argv, "" if backend == "muse" else full_prompt, env=env, repo_root=repo_root, artifact_dir=artifact_dir,
                        backend=backend, options=options, parent_session_id=parent_session_id,
                        timeout_s=timeout_s, on_spawn=on_spawn, stdout=out, stderr=err,
                    )
            finally:
                _redact_capture(artifact_dir / "stdout.jsonl")
                _redact_capture(artifact_dir / "stderr.txt")
            attempts.append({
                "attempt": attempt + 1, "pid": proc.pid,
                "birth": getattr(proc, "birth_epoch", None), "exit_code": proc.returncode,
            })
            if proc.returncode == 0 or attempt >= _PROVIDER_STREAM_RETRIES:
                break
            keep = f".attempt{attempt + 1}"
            try:
                prior = (artifact_dir / "stderr.txt").read_text(encoding="utf-8", errors="replace")
            except OSError:
                prior = ""
            if not _PROVIDER_STREAM_ERR.search(prior):
                break
            for name in ("stdout.jsonl", "stderr.txt"):
                src, dst = artifact_dir / name, artifact_dir / (name + keep)
                try:
                    dst.write_bytes(src.read_bytes())
                except OSError:
                    pass
            attempt += 1
    except subprocess.TimeoutExpired as exc:
        raise AgentFailed(f"{backend} agent timed out after {timeout_s}s") from exc
    except OSError as exc:
        raise AgentFailed(f"{backend} spawn failed: {exc}") from exc
    finally:
        chunk_key = options.get("chunkKey")
        transcript_record.record(
            artifact_dir, backend=backend, label=str(options.get("label") or artifact_dir.name),
            transcript=transcript_record.host_transcript_path(
                "claude-headless" if backend == "claude" else backend, artifact_dir),
            chunk_key=chunk_key if isinstance(chunk_key, str) and chunk_key else None)
        if backend == "codex":
            writeback_codex_auth(env)
    receipt = {"pid": proc.pid, "exit_code": proc.returncode, "backend": backend, "label": options.get("label")}
    if scope_advisory:
        receipt["worker_scope_advisory"] = scope_advisory
    if launch_projection:
        receipt["skills_projection"] = projection_receipt(launch_projection[0])
    receipt["attempts"] = [
        {**a, "launch_id": launch_projection[0].launch_id, "generation": launch_projection[0].generation}
        if launch_projection else a
        for a in attempts
    ]
    (artifact_dir / "process.json").write_text(json.dumps(receipt), encoding="utf-8")
    worker_pointers.write_pointer(artifact_dir, worker_pointers.KIND_SESSION, receipt.get("native_thread_id"))
    denial = policy_denial(artifact_dir) if backend != "claude" else None
    if denial and proc.returncode != 0:
        raise AgentPolicyDenied(denial)
    if proc.returncode != 0:
        exhausted = backend_exhaustion(artifact_dir, backend)
        if exhausted:
            raise exhausted
        raise AgentFailed(
            f"{backend} agent exited {proc.returncode}; see {artifact_dir / 'stderr.txt'} "
            f"and {artifact_dir / 'stdout.jsonl'}"
        )
    try:
        if backend == "claude":
            envelope = _claude_envelope((artifact_dir / "stdout.jsonl").read_text(encoding="utf-8"))
            if envelope.get("is_error"):
                raise AgentFailed(f"claude reported an error: {envelope.get('result', '')}")
            value = envelope.get("structured_output") if schema is not None else envelope.get("result")
            if schema is not None and value is None:
                value = json.loads(envelope["result"])
        elif backend == "muse":
            text = _muse_text(artifact_dir / "stdout.jsonl")
            value = _first_json_value(text) if schema is not None else text
        else:
            text = last.read_text(encoding="utf-8")
            value = _first_json_value(text) if schema is not None else text
        if schema is not None:
            value = fill_omitted_nullable(unwrap_rpc_envelope(value, schema), schema)
            value = clamp_max_length(value, schema)
            jsonschema.validate(value, schema)
    except (OSError, ValueError, KeyError, jsonschema.ValidationError) as exc:
        if (isinstance(exc, (json.JSONDecodeError, jsonschema.ValidationError))
                and backend == "codex" and schema is not None and not _reask):
            return _reask_unparsable(exc, last, prompt, options, schema, repo_root, artifact_dir, backend, timeout_s,
                                     on_spawn, parent_session_id, content_root)
        if denial:
            raise AgentPolicyDenied(denial) from exc
        raise AgentFailed(f"{backend} returned no schema-valid result: {exc}") from exc
    if backend != "claude":
        refused = _refused_submit_outputs(artifact_dir / "stdout.jsonl")
        if refused and _is_refusal_only(value, refused):
            raise AgentFailed(f"{backend} agent's only output is a refused engine_ask.submit: {refused[-1][-300:]}")
    (artifact_dir / "result.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return value
