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
from sys import platform as _platform
from typing import Mapping, Optional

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


def minted_step(script_path: Optional[str] = None) -> str:
    """One sentence for a run already minted but not started (a `fire:false` submit): start it, never re-submit."""
    target = f" `{script_path}`" if script_path else ""
    return (
        "Keep this mint staged during a Group EM hold. After admission, "
        f"fire its deferred script{target} with `coordinator-invoke workflow.fire` once. "
        "Retain the existing receipt and do not call engine_ask.submit again."
    )


def staged_step(script_path: Optional[str] = None) -> str:
    """One sentence for a minted run held back by a recorded admission hold: staged, nothing to fire now."""
    target = f" `{script_path}`" if script_path else ""
    return (
        f"The minted run{target} is staged and fires when the admission hold lifts; "
        "leave it, and do not fire or re-submit it now."
    )


def staged_pending(
    session_id: Optional[str],
    state_dir: Optional[Path] = None,
    hold_dir: Optional[Path] = None,
) -> Optional[str]:
    """The pending minted script path ("" when unreadable) while an admission hold is in force; else None.

    The note's age is ignored while the hold is live and its mtime refreshed, so the mint still fires
    once after the hold lifts, however long the hold ran. The note is never consumed here."""
    if not session_id:
        return None
    try:
        f = (state_dir if state_dir is not None else _counter_dir()) / f"{_safe_sid(session_id)}.minted"
        if not f.is_file():
            return None
        from coordinator_core.group_em import box_hold

        if box_hold.read_hold(directory=hold_dir) is None:
            return None
        try:
            f.touch()
        except OSError:
            pass
        try:
            return f.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    except Exception:
        return None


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
    *,
    codex_env: Mapping[str, str] | None = None,
) -> str:
    """The session's nag: full `fire_step` on the first call, then "" (the nag reaches the model once).

    A pending mint note still answers with `minted_step`. `repeat=True` opts a caller into the terse
    `[engine-ask nag #N]` line on later calls. "" means no signal: callers must not emit it.

    `edit_size` is the measured (files, lines) of the EM's uncommitted hand edit; when given, the
    text leads with it against the XS bound. `edit_size_truncated` says the count stopped early,
    so the figures are lower bounds and read "at least".
    """
    n = _bump(session_id or "", state_dir)
    staged = staged_pending(session_id, state_dir)
    minted = _take_minted(session_id, state_dir) if session_id and staged is None else None
    lead = ""
    if edit_size is not None:
        from coordinator_core.session import xs_lane_budget

        files, lines = edit_size
        lead = (
            f"Your uncommitted hand edit is {'at least ' if edit_size_truncated else ''}{files} files / {lines} lines, "
            f"past the XS bound "
            f"({xs_lane_budget.BUDGET_FILES} files / {xs_lane_budget.BUDGET_LINES} lines). "
        )
    if staged is not None:
        return lead + staged_step(staged or None)
    if minted is not None:
        return lead + minted_step(minted or None)
    if n <= 1:
        return lead + fire_step(sizing_rel, host, codex_env=codex_env)
    if not repeat:
        return ""
    command = fire_command(sizing_rel, host, codex_env=codex_env)
    if host in NO_WORKFLOW_HOSTS:
        return (
            f"{NAG_REPEAT_PREFIX} #{n}] {lead}Reconcile any prior mint or fire receipt first. "
            f"For new work after admission, call `{command}` once."
        )
    return f"{NAG_REPEAT_PREFIX} #{n}] {lead}call `{command}`, once."
