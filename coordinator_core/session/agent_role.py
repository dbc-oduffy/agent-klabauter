"""Audience classification is separate from job mode and grants no engine authority."""
from __future__ import annotations

import uuid

ROLE_ENV = "COORDINATOR_AGENT_ROLE"
WORKER_MARKER_ENV = "COORDINATOR_AGENT_WORKER"
_TRUE = ("1", "true", "yes")
ROLES = frozenset({"em", "worker", "workflow-agent", "reviewer", "unknown"})
SOURCES = frozenset({"startup", "resume", "clear", "compact", "fork"})


def headless_claude_entrypoint(env) -> bool:
    """True when env says this Claude Code process was launched through the SDK (`claude -p`): a headless child, never a top-level session."""
    value = env.get("CLAUDE_CODE_ENTRYPOINT")
    return isinstance(value, str) and value.startswith("sdk")


def explicit_worker_marker(env) -> bool:
    """True when env carries the worker marker or a non-`em` role; the one marker set for every refusal surface."""
    if str(env.get(WORKER_MARKER_ENV, "")).lower() in _TRUE:
        return True
    role = env.get(ROLE_ENV)
    return bool(role) and role != "em"


def _engine_issued_contract(env) -> bool:
    """True when env marks a `codex exec` as delegated, never a human-launched root.

    `independent_child_env` stamps ROLE/PARENT on engine children. A bare `codex exec` run from a
    Claude agent's Bash (the family-stage-runner on non-Windows) carries neither, but inherits
    CLAUDECODE; without it that exec classifies as a root EM and codex refuses worker tasks.
    """
    return bool(env.get(ROLE_ENV) or env.get("COORDINATOR_PARENT_SESSION_ID") or env.get("CLAUDECODE"))


def classify(payload, env, *, native_main: bool = False, exec_worker: bool = False, native_role=None):
    if payload.get("hook_event_name") == "SubagentStart" or payload.get("agent_id"):
        return "worker"
    if str(env.get("COORDINATOR_AGENT_WORKER", "")).lower() in ("1", "true", "yes"):
        return "worker"
    explicit = env.get(ROLE_ENV)
    if explicit:
        if not isinstance(explicit, str) or explicit not in ROLES:
            return "unknown"
        if explicit != "em":
            return explicit
        if exec_worker:
            return "reviewer" if native_role == "reviewer" else "worker"
    if exec_worker:  # reached only without an explicit ROLE_ENV
        if native_role == "reviewer":
            return "reviewer"
        if _engine_issued_contract(env):
            return "worker"
        native_main = True  # root `codex exec`: no engine-issued contract, so not an engine child.
    if env.get("COORDINATOR_JOB_MODE") in ("blitz", "cron"):
        return "unknown"
    if not native_main or payload.get("hook_event_name") != "SessionStart" or payload.get("source") not in SOURCES:
        return "unknown"
    try:
        uuid.UUID(payload["session_id"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return "unknown"
    return "em"


# Arity observed with local `codex --help` (2026-11-08). Unknown options fail
# unclassified instead of guessing whether a later `exec` token is a value.
_VALUE_OPTIONS = frozenset({"--config", "--enable", "--disable", "--remote",
    "--remote-auth-token-env", "--image", "--model", "--local-provider", "--profile",
    "--sandbox", "--cd", "--add-dir", "--ask-for-approval"})
_SHORT_VALUE = frozenset({"c", "i", "m", "p", "s", "C", "a"})
_SWITCH_OPTIONS = frozenset({"--strict-config", "--oss", "--approve-for-me",
    "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
    "--worktree", "--search", "--no-alt-screen", "--no-daemon"})
_OTHER_COMMANDS = frozenset({"login", "logout", "mcp", "plugin", "remote-control", "app",
    "completion", "update", "doctor", "sandbox", "debug", "apply", "a", "queue", "archive",
    "delete", "migrate-rollouts", "migrate-nfs-db", "unarchive", "cloud", "exec-server", "features", "help"})


def observed_cli_audience(argv):
    """Classify observed native argv without mistaking option values for commands."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return "unknown"
    index = 1
    image_seen = False
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            return "em" if len(argv) - index <= 2 else "unknown"
        key, equal, value = arg.partition("=")
        if key in _VALUE_OPTIONS:
            if equal:
                if not value:
                    return "unknown"
                index += 1
            else:
                if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                    return "unknown"
                index += 2
            image_seen |= key == "--image"
            continue
        if len(arg) >= 2 and arg[0] == "-" and arg[1] in _SHORT_VALUE:
            if len(arg) == 2:
                if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                    return "unknown"
                index += 2
            else:
                index += 1
            image_seen |= arg[1] == "i"
            continue
        if arg in _SWITCH_OPTIONS:
            index += 1
            continue
        if arg.startswith("-"):
            return "unknown"
        # --image accepts multiple files. A subsequent bare token may be a file
        # or a subcommand; refuse EM classification for that ambiguous shape.
        if image_seen:
            return "unknown"
        if arg in ("exec", "e"):
            return "worker"
        if arg in ("review", "r"):
            return "reviewer"
        if arg in ("app-server", "resume", "fork", "agents"):
            return "em"
        if arg in _OTHER_COMMANDS:
            return "unknown"
        return "em" if index == len(argv) - 1 else "unknown"  # One interactive prompt.
    return "em"


def observed_cli_launch(argv):
    role = observed_cli_audience(argv)
    return {"native_main":role == "em", "exec_worker":role in ("worker", "reviewer"),
            "native_role":role}


_AGY_PRINT_FLAGS = frozenset({"-p", "--print"})
_AGY_NON_INTERACTIVE_SUBCOMMANDS = frozenset({"plugin", "login", "logout", "help", "version", "mcp"})


def observed_agy_audience(argv):
    """Classify observed Agy CLI/daemon argv: interactive Agy is 'em'; headless -p/--print or utility subcommands are 'unknown'."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return "unknown"
    for arg in argv[1:]:
        if arg == "--":
            break
        key, _, _ = arg.partition("=")
        if key in _AGY_PRINT_FLAGS or arg in ("-h", "--help", "-v", "--version"):
            return "unknown"
    for arg in argv[1:]:
        if arg == "--":
            break
        if arg.startswith("-"):
            continue
        if arg in _AGY_NON_INTERACTIVE_SUBCOMMANDS:
            return "unknown"
        break
    return "em"


def observed_agy_launch(argv):
    role = observed_agy_audience(argv)
    return {"native_main": role == "em", "exec_worker": False, "native_role": role}


_GROK_HEADLESS_FLAGS = frozenset({"-p", "--print", "--prompt"})
_GROK_NON_INTERACTIVE_SUBCOMMANDS = frozenset({"login", "logout", "help", "version", "mcp", "config"})


def observed_grok_audience(argv):
    """Classify observed Grok CLI argv: interactive `grok` is 'em'; headless -p/--print or utility subcommands are 'unknown'."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return "unknown"
    for arg in argv[1:]:
        if arg == "--":
            break
        key, _, _ = arg.partition("=")
        if key in _GROK_HEADLESS_FLAGS or arg in ("-h", "--help", "-v", "--version"):
            return "unknown"
    for arg in argv[1:]:
        if arg == "--":
            break
        if arg.startswith("-"):
            continue
        if arg in _GROK_NON_INTERACTIVE_SUBCOMMANDS:
            return "unknown"
        break
    return "em"


def observed_grok_launch(argv):
    role = observed_grok_audience(argv)
    return {"native_main": role == "em", "exec_worker": False, "native_role": role}


_VIBE_HEADLESS_FLAGS = frozenset({"-p", "--prompt", "--prompt-file"})
_VIBE_NON_INTERACTIVE_SUBCOMMANDS = frozenset({"mcp", "config", "help", "exec"})
_MUSE_NON_INTERACTIVE_SUBCOMMANDS = frozenset({"config", "export", "trace", "model-profile", "skills", "voice",
    "plugins", "sandbox", "schema", "serve", "mxp", "acp", "session-message", "sessions", "mcp", "auth", "login",
    "logout", "usage", "init", "help"})


def _interactive_audience(argv, headless, subcommands):
    """'em' for an interactive launch; any headless flag or utility subcommand before `--` is 'unknown', `exec` 'worker'."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return "unknown"
    args = list(argv[1:argv.index("--")] if "--" in argv else argv[1:])
    if any(a.partition("=")[0] in headless or a in ("-h", "--help", "-v", "-V", "--version") for a in args):
        return "unknown"
    if any(a in subcommands for a in args):
        return "unknown"
    return "worker" if "exec" in args else "em"


def observed_vibe_audience(argv):
    return _interactive_audience(argv, _VIBE_HEADLESS_FLAGS, _VIBE_NON_INTERACTIVE_SUBCOMMANDS)


def observed_vibe_launch(argv):
    role = observed_vibe_audience(argv)
    return {"native_main": role == "em", "exec_worker": role == "worker", "native_role": role}


_MUSE_HEADLESS_FLAGS = frozenset({"-p", "--print", "--prompt"})


def observed_muse_audience(argv) -> str:
    """Classify observed Muse argv: interactive is 'em'; -p/--print, utility subcommands 'unknown', `exec` 'worker'.

    The shim's `--contributor-mode <value>` pair is dropped first so its value is never read as a subcommand."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        return "unknown"
    args, skip = [argv[0]], False
    for arg in argv[1:]:
        if skip:
            skip = False
        elif arg == "--contributor-mode":
            skip = True
        elif not arg.startswith("--contributor-mode="):
            args.append(arg)
    return _interactive_audience(args, _MUSE_HEADLESS_FLAGS, _MUSE_NON_INTERACTIVE_SUBCOMMANDS)


def observed_muse_launch(argv) -> dict:
    role = observed_muse_audience(argv)
    return {"native_main": role == "em", "exec_worker": role == "worker", "native_role": role}


def native_launch():
    """Observed native ancestry only; never infer a role from a PID alone."""
    try:
        import os
        import psutil
        for process in psutil.Process(os.getpid()).parents():
            if process.name().lower().removesuffix(".exe") == "codex":
                argv = process.cmdline()
                return observed_cli_launch(argv)
    except Exception:
        pass
    return observed_cli_launch([])

def role_for_caller(caller_env, session_id) -> str:
    """Return caller authority from carried env plus its own validated host row.

    Explicit non-EM markers always win over any parent/daemon EM identity.
    `em` is returned only for the exact live registered caller whose row was
    classified as EM by its native SessionStart. Missing/invalid state is unknown.
    A workflow-agent still needs the engine's assigned-script delegation gate.
    """
    env = caller_env or {}
    if str(env.get(WORKER_MARKER_ENV, "")).lower() in _TRUE:
        return "worker"
    explicit = env.get(ROLE_ENV)
    if explicit and explicit != "em":
        return explicit if isinstance(explicit, str) and explicit in ROLES else "unknown"
    from coordinator_core.session import host_session_registry
    row = host_session_registry.lookup(session_id) or host_session_registry.lookup_claude(session_id)
    if not isinstance(row, dict) or row.get("session_id") != session_id:
        return _harness_em_or_unknown(env, session_id)
    role = row.get("role", "unknown")
    return role if isinstance(role, str) and role in ROLES else "unknown"


def _harness_em_or_unknown(env, session_id) -> str:
    """Return `em` for a live top-level Claude or Mistral harness session with no engine contract.

    A subagent shares its parent's session id, so the registry cannot tell them
    apart; only the worker marker (stamped by the Bash hook) does, and it is
    refused before this rung.
    """
    if explicit_worker_marker(env):
        return "worker"
    if env.get("COORDINATOR_PARENT_SESSION_ID"):
        return "unknown"
    try:
        from coordinator_core.session import core, harness_registry
        record = harness_registry.lookup(session_id)
        if record is None or getattr(record, "provider", "claude") not in ("claude", "mistral"):
            return "unknown"
        return "em" if core.stable_pid_alive(record.pid, stored_start_epoch=repr(record.start_epoch)) else "unknown"
    except (ImportError, AttributeError, OSError, ValueError, TypeError):
        return "unknown"


role_for_event = classify
