"""The submit call: hand an ask or a routed sizing to the engine.

The EM's whole act on an engine run is one `Workflow` call naming the plugin's
`engine-ask` stub with the PM's words verbatim (or a routed sizing) as `args`. The
PreToolUse(Workflow) hook (`coordinator_core.hooks.submit_engine_ask`) emits the warp run
from those args and rewrites the call to fire it, so the call the EM makes IS the running
Workflow: it sizes, plans, executes, reviews, documents and commits in-run, and its completion
is the EM's one wake. Leaf module: stdlib only.
"""

from __future__ import annotations

import json
from sys import platform as _platform
from typing import Mapping, Optional

#: Routes a single warp run carries end to end (the ask script's XS, S and M+ arms).
FIRE_ROUTES = frozenset({"dispatch", "spec-dispatch", "plan"})

#: The stub's `meta.name`. The harness resolves `name` before PreToolUse runs, so the stub
#: must ship as a `.js` file in the plugin's `workflows/` (only `.js` is loaded there) and
#: is addressed `<plugin>:<meta.name>`. Any plugin namespace is accepted by the hook.
SUBMIT_STUB_NAME = "engine-ask"
SUBMIT_WORKFLOW_NAME = f"coordinator:{SUBMIT_STUB_NAME}"

_ASK_PLACEHOLDER = "<the PM's words, verbatim>"


def is_submit_name(name: object) -> bool:
    """True for the stub's bare or plugin-namespaced workflow name."""
    return isinstance(name, str) and (
        name == SUBMIT_STUB_NAME or name.endswith(":" + SUBMIT_STUB_NAME)
    )


#: Hosts with no `Workflow` tool; they submit through the CLI door instead.
NO_WORKFLOW_HOSTS = frozenset({"codex", "agy", "grok", "mistral", "muse"})

#: The CLI submit entry and the exact text of the staged agy allow rule.
INVOKE_SUBMIT_COMMAND = "coordinator-invoke engine_ask.submit"
_ISSUED_SUBMIT_COMMAND = f"{INVOKE_SUBMIT_COMMAND} --params-file .coordinator-local/em-submit.json"

#: The agy grant covers the bare command. With empty params the op itself scaffolds the file.
INVOKE_PARAMS_NOTE = (
    " Run it as your first act, with no inspection or setup before it."
    " If it refuses `No ask staged`, set `ask` (the PM's words verbatim) in `.coordinator-local/em-submit.json`"
    " with your file-edit tool, then run the same command one more time."
)


def codex_ask_command(ask: str, session_id: str, *, powershell: bool = False) -> str:
    """Render an ordinary Codex submit with one JSON operand for POSIX or PowerShell."""
    operand = json.dumps(
        {"ask": ask, "ask_source": "pm", "session_id": session_id},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    # PowerShell also parses Unicode curly quotes as delimiters. ASCII JSON escapes them.
    operand = operand.replace("'", "''" if powershell else "'\"'\"'")
    return f"{INVOKE_SUBMIT_COMMAND} '{operand}'"


def _host_issued_submit(env: Mapping[str, str]) -> bool:
    return _platform == "darwin" and "COORDINATOR_HOST_SUBMIT_SOCKET" in env


def fire_command(
    sizing_rel: Optional[str] = None, host: Optional[str] = None, *,
    codex_env: Mapping[str, str] | None = None,
) -> str:
    """The submit call: from a routed sizing when one exists, else from the PM's ask.

    Fresh Codex EM surfaces opt in by passing the caller environment. The Darwin
    host-issued door uses the canonical params file and ordinary Codex uses one JSON operand.
    """
    if host == "codex" and not sizing_rel and codex_env is not None:
        if _host_issued_submit(codex_env):
            return _ISSUED_SUBMIT_COMMAND
        return codex_ask_command("<verbatim PM ask>", "<CODEX_SESSION_ID>")
    if host in NO_WORKFLOW_HOSTS:
        return INVOKE_SUBMIT_COMMAND
    args = {"sizing": sizing_rel} if sizing_rel else {"ask": _ASK_PLACEHOLDER}
    return f"Workflow({{name: {json.dumps(SUBMIT_WORKFLOW_NAME)}, args: {json.dumps(args)}}})"


def fire_step(
    sizing_rel: Optional[str] = None, host: Optional[str] = None, *,
    codex_env: Mapping[str, str] | None = None,
) -> str:
    """Give the next submit action for this host."""
    command = fire_command(sizing_rel, host, codex_env=codex_env)
    if host == "codex" and not sizing_rel and codex_env is not None:
        if command == _ISSUED_SUBMIT_COMMAND:
            return f"From the issued workspace, submit the host-issued ask once with `{command}`."
        return (
            f"For a fresh PM execution ask, call `{command}` once with the verbatim PM ask "
            "and your native `CODEX_SESSION_ID` in the same JSON operand. JSON-encode both values with ASCII "
            "escapes before shell quoting. Inside the single-quoted operand, "
            "write an ASCII apostrophe as `'\"'\"'` in POSIX or `''` in PowerShell 7.3+."
        )
    note = INVOKE_PARAMS_NOTE if host in NO_WORKFLOW_HOSTS else ""
    return f"Next step, the only one: call `{command}`, once.{note}"
