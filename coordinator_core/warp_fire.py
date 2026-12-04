"""The one next step every EM-facing guard and the sizing output name: submit the ask to the engine.

The EM's whole act on an engineering ask is one `Workflow` call naming the plugin's
`engine-ask` stub with the PM's words verbatim (or a routed sizing) as `args`. The
PreToolUse(Workflow) hook (`coordinator_core.hooks.submit_engine_ask`) emits the warp run
from those args and rewrites the call to fire it, so the call the EM makes IS the running
Workflow: it sizes, plans, executes, reviews, documents and commits in-run, and its completion
is the EM's one wake. Guards that stop an EM from working by hand name this and nothing else,
so no guard leaves the next dispatch to the EM's judgment. Leaf module: stdlib plus `temp_layout` only.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from coordinator_core.temp_layout import managed_tempdir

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

#: The non-Claude route; the same text as the agy allow rule (`unimatrix-install.AGY_ALLOW_RULE`).
#: No `--params-file`: the invoke CLI errors on a missing file before the op runs, while empty params make
#: `engine_ask_submit` read (or scaffold) `CANONICAL_PARAMS_PATH` itself.
INVOKE_SUBMIT_COMMAND = "coordinator-invoke engine_ask.submit"

#: Appended to `fire_step` for `NO_WORKFLOW_HOSTS`. It must not tell the caller to inspect or prepare
#: anything before the first call: the agy grant covers only that exact command, so any shell probe
#: ahead of it is auto-denied. The call itself stages the params file; the only follow-up is a file write
#: and the same command again.
INVOKE_PARAMS_NOTE = (
    " Run it as your first act, with no inspection or setup before it."
    " If it refuses `No ask staged`, set `ask` (the PM's words verbatim) in `.coordinator-local/em-submit.json`"
    " with your file-edit tool, then run the same command one more time."
)


def fire_command(sizing_rel: Optional[str] = None, host: Optional[str] = None) -> str:
    """The submit call: from a routed sizing when one exists, else from the PM's ask.

    A host in `NO_WORKFLOW_HOSTS` gets `INVOKE_SUBMIT_COMMAND` (the params file carries the args);
    any other host, or none, keeps the `Workflow({...})` call.
    The sizing is not carried on the CLI route: the params file holds it (`sizing`).
    """
    if host in NO_WORKFLOW_HOSTS:
        return INVOKE_SUBMIT_COMMAND
    args = {"sizing": sizing_rel} if sizing_rel else {"ask": _ASK_PLACEHOLDER}
    return f"Workflow({{name: {json.dumps(SUBMIT_WORKFLOW_NAME)}, args: {json.dumps(args)}}})"


def minted_step(script_path: Optional[str] = None) -> str:
    """One sentence for a run already minted but not started (a `fire:false` submit): start it, never re-submit."""
    target = f" `{script_path}`" if script_path else ""
    return (
        "Keep this mint staged during a Group EM hold. After admission, "
        f"fire its deferred script{target} with `coordinator-invoke workflow.fire` once. "
        "Retain the existing receipt and do not call engine_ask.submit again."
    )


def fire_step(sizing_rel: Optional[str] = None, host: Optional[str] = None) -> str:
    """One sentence: make the submit call, once."""
    note = INVOKE_PARAMS_NOTE if host in NO_WORKFLOW_HOSTS else ""
    return f"Next step, the only one: call `{fire_command(sizing_rel, host)}`, once.{note}"


NAG_REPEAT_PREFIX = "[engine-ask nag"


def _counter_dir() -> Path:
    return managed_tempdir() / "coordinator-engine-ask-nag"


#: A minted-run note older than this no longer describes the session's last submit.
_MINTED_TTL_S = 600


def _safe_sid(session_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id) or "none"


def note_minted(session_id: Optional[str], script_path: str, state_dir: Optional[Path] = None) -> None:
    """Record that this session just minted a run whose deferred script is `script_path`.

    The session's next `nag_text` names starting it (`minted_step`) instead of a submit. Best effort."""
    if not session_id:
        return
    try:
        d = state_dir if state_dir is not None else _counter_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{_safe_sid(session_id)}.minted").write_text(script_path, encoding="utf-8")
    except OSError:
        pass


def _take_minted(session_id: str, state_dir: Optional[Path]) -> Optional[str]:
    """The script path `note_minted` left for this session ("" when unreadable), consuming it; None when none."""
    try:
        f = (state_dir if state_dir is not None else _counter_dir()) / f"{_safe_sid(session_id)}.minted"
        if not f.is_file():
            return None
        if time.time() - f.stat().st_mtime > _MINTED_TTL_S:
            f.unlink(missing_ok=True)
            return None
        try:
            path = f.read_text(encoding="utf-8").strip()
        except OSError:
            path = ""
        f.unlink(missing_ok=True)
        return path
    except OSError:
        return None


def _bump(session_id: str, state_dir: Optional[Path]) -> int:
    """Increment and return this session's nag count; a storage failure counts as the first."""
    safe = _safe_sid(session_id)
    try:
        d = state_dir if state_dir is not None else _counter_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{safe}.count"
        try:
            n = int(f.read_text(encoding="ascii").strip() or "0")
        except (OSError, ValueError):
            n = 0
        n += 1
        f.write_text(str(n), encoding="ascii")
        return n
    except OSError:
        return 1


def nag_text(
    session_id: str,
    sizing_rel: Optional[str] = None,
    state_dir: Optional[Path] = None,
    host: Optional[str] = None,
    edit_size: Optional[tuple[int, int]] = None,
    edit_size_truncated: bool = False,
    repeat: bool = False,
) -> str:
    """The session's nag: full `fire_step` on the first call, then "" (the nag reaches the model once).

    A pending mint note still answers with `minted_step`. `repeat=True` opts a caller into the terse
    `[engine-ask nag #N]` line on later calls. "" means no signal: callers must not emit it.

    `edit_size` is the measured (files, lines) of the EM's uncommitted hand edit; when given, the
    text leads with it against the XS bound. `edit_size_truncated` says the count stopped early,
    so the figures are lower bounds and read "at least".
    """
    n = _bump(session_id or "", state_dir)
    minted = _take_minted(session_id, state_dir) if session_id else None
    lead = ""
    if edit_size is not None:
        from coordinator_core.session import xs_lane_budget

        files, lines = edit_size
        lead = (
            f"Your uncommitted hand edit is {'at least ' if edit_size_truncated else ''}{files} files / {lines} lines, "
            f"past the XS bound "
            f"({xs_lane_budget.BUDGET_FILES} files / {xs_lane_budget.BUDGET_LINES} lines). "
        )
    if minted is not None:
        return lead + minted_step(minted or None)
    if n <= 1:
        return lead + fire_step(sizing_rel, host)
    if not repeat:
        return ""
    if host in NO_WORKFLOW_HOSTS:
        return (
            f"{NAG_REPEAT_PREFIX} #{n}] {lead}Reconcile any prior mint or fire receipt first. "
            f"For new work after admission, call `{fire_command(sizing_rel, host)}` once."
        )
    return f"{NAG_REPEAT_PREFIX} #{n}] {lead}call `{fire_command(sizing_rel, host)}`, once."
