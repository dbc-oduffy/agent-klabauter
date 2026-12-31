#!/usr/bin/env python3
"""
coordinator/bin/hook-run.py — the ONE command-door entrypoint for every
`hooks.<name>` op DoE registers (W4-C16, docs/plans/2026-09-18-doe-holds-no-
scripts.md).

The W4-C1 verdict chose command/native-door for wave 4's hook bodies, and the
door resolves only `coordinator/bin/<name>.py` — never a hook-body module
under `coordinator_core/hooks/` directly. This file IS that one resolved
image: DoE registers every wave-4 hook as `<settings-bin>/hook-run
hooks.<name>`, so `hooks.<name>` travels as argv[1] rather than each hook
growing its own `coordinator/bin/<name>.py` shim.

Contract:
    argv[1]   — the op to dispatch. MUST start with "hooks." — refused
                (exit 2, nothing on stdout) for anything else, so a
                registration typo can never reach an unrelated op through
                this door.
    --stdin-hook — optional, precedes the op name, any order with
                --advisory. A no-op here (this image always reads the event
                from stdin); it exists so hooks.json can exec hook-run
                directly with one argv shape.
    --advisory — optional, precedes the op name: `hook-run --advisory
                hooks.<name>`. For advisory hooks, never guards: any
                dispatch failure (engine unreachable, any HookDispatchError
                including METHOD_NOT_FOUND) answers empty stdout / exit 0.
                A successful result passes through unchanged. The caller
                declares it because METHOD_NOT_FOUND cannot say whether a
                missing op was a guard. No flag: the loud envelope.
    --when-applies=<leg>[,<leg>...] -- <command...> — after any leading flags: always starts
                <command> with inherited streams and returns its exit code; imports nothing from the
                engine. A missing `--`/command or an unstartable command: one stderr line, exit 1.
    stdin     — the harness's own hook event JSON (session_id, cwd,
                hook_event_name, tool_name, tool_input, ...), same shape
                every existing cold hook script already reads.
    stdout    — the hook response envelope, rendered through the SAME
                translation `coordinator_core/warm/hook_http.py` applies
                over its own transport:
                  - `payload_from_event` builds the op's `params.payload`
                    from the raw event (env-diet forwarding, computed
                    `plugin_root`) — imported, never re-derived, so a
                    command-door fire and a warm-http fire see the same
                    payload shape for the same event.
                  - `unreachable_response` / `is_blocking_event` render the
                    "guard did not run" envelope on a dispatch failure — the
                    module's own obligation 3: a guard that cannot run must
                    never read as a guard that passed.
    exit code — 0 on every dispatch outcome, an unimportable engine included
                (a loud pass, see `_engine_down_pass`), except the two
                argv-contract refusals above (missing/non-"hooks." argv[1],
                unknown op), which exit 2 without --advisory and keep their
                stderr line but exit 0 under --advisory: an advisory hook
                never exits 2.
                The verdict itself always travels in the JSON body, never in
                the exit code: `hooks.*` op handlers already return the full
                harness envelope (`_hook_envelope.py`'s shape builders), so
                there is no second, exit-code-encoded copy of the decision
                to keep in sync with the body.

`--check-all` verb (batch registration verification, no dispatch of any
kind): `hook-run --check-all` reads op names from stdin, one per line, or
from `@<file>` when argv[1] is `@<path>`; blank lines and `#`-prefixed
comments are ignored. A retired name (`_RETIRED_HOOK_OPS`) counts as known:
calling it is answered with silence. Each other name is resolved against the installed engine's
registry (`coordinator_core.ops._registry_map.resolves`) WITHOUT dispatching
it — no op body ever runs, no hook fires. This answers "is this name
registered", not "does this hook work": registration is a necessary
precondition for a hook to fire at all, but a registered op can still refuse
at runtime for reasons `--check-all` never probes (a required payload field
absent, a scope gate, etc.) — resolving is not a claim that every resolved
op executes cleanly. Exit codes:
    0 — every name resolves or is retired (a summary line on stdout states the count and
        repeats the registration-is-not-execution boundary).
    2 — engine resolved, one or more names do not (or a name does not start
        with "hooks." — also reported as unresolved rather than crashing).
        A real finding: the caller (DoE's pre-commit gate) blocks on this.
        Each unresolved name is printed on stdout, one per line.
    3 — infrastructure failure, not a finding: the engine root itself is
        unresolvable, the resolved engine is missing the registry-
        introspection module (a stale/unreachable mirror), or the probe
        raised for any other reason. The caller warns rather than blocks —
        collapsing this onto exit 2 would block a commit that is in fact
        correct over a broken mirror, and the only escape from a gate that
        cries wolf on its own infrastructure is disabling it, which is worse
        than not having the gate. Distinct stderr text per cause.
Both the 2 and 3 paths print the resolved engine root and its sha on
stderr, so a failure is attributable to a tree.

Dispatch is IN PROCESS via `coordinator_core.ipc.dispatch_from_hook` — never
`coordinator/bin/lib/cc_invoke.py`'s `cc_invoke`, which spawns a SECOND cold
interpreter to reach the engine. This file already runs under the resolved
engine's own interpreter (via `require_dispatch_engine_on_path`'s sys.path
splice), so a subprocess spawn here would reintroduce exactly the
per-fire cold-interpreter tax this plan exists to retire.

No per-hook shim, no http registration: `warm_guard.evaluate` and this
file's `hooks.*` dispatch are deliberately separate paths (http fails open
on a blocking guard and is never dialled for SessionStart — see W4-C1's
verdict artifact); a hook landing on the command/native-door shape reaches
its op through this one file, unconditionally.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C16, W4-C1
"""

from __future__ import annotations

import json
import os
import re
import sys


def _read_stdin_bytes() -> bytes:
    """The event's own UTF-8 bytes: a text read would decode them with the console code page."""
    buffer = getattr(sys.stdin, "buffer", None)
    return buffer.read() if buffer is not None else sys.stdin.read().encode("utf-8")


_SUBMISSION_RE = re.compile(r'(?<![A-Za-z_])name\\?"\s*:\s*\\?"(?:[^"\\]*:)?(engine-ask|bug-blitz)')
_CUT_SUBMISSION_TEXT = (
    "The engine could not read this Workflow submission: the hook payload was cut off, so nothing "
    "in it was checked. If no run starts, submit it again."
)


def _is_cut_submission(raw: str) -> bool:
    """A payload that does not parse but names a PreToolUse engine-ask or bug-blitz Workflow call."""
    if '"Workflow"' not in raw or '"PreToolUse"' not in raw or _SUBMISSION_RE.search(raw) is None:
        return False
    try:
        json.loads(raw)
    except ValueError:
        return True
    return False


def _read_stdin() -> str:
    """external-constraint: the harness writes UTF-8 whatever the locale, so stdin's own codec (cp1252 on
    Windows without PYTHONUTF8) would raise or misread. Bytes that are not UTF-8 -- a cut can land inside
    a character -- are replaced, so the rest of the command is still judged."""
    buffer = getattr(sys.stdin, "buffer", None)
    return sys.stdin.read() if buffer is None else buffer.read().decode("utf-8", "replace")


def _read_event(raw: str) -> dict:
    if not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return {}
    return obj if isinstance(obj, dict) else {}


_CONTINUATION_EVENTS = frozenset({"Stop", "SubagentStop"})  # hook_http._CONTINUATION_EVENTS, inlined
_ENGINE_DOWN_TEXT = {
    "not_found": (
        "the coordinator engine was not found or is not running (looked in %s).",
        "To fix it, reinstall or update the coordinator plugin, or set COORDINATOR_ENGINE_ROOT "
        "to the engine's folder.",
        "engine not found",
    ),
    "broken": (
        "the coordinator engine was found but is broken or too old to run this check.",
        "To fix it, update the coordinator plugin and restart the session.",
        "engine broken or too old",
    ),
}


def _engine_down_log(event_name: "str | None", cause: str, detail: str, session_id: "str | None") -> tuple:
    """Append `detail` whole to `<settings home>/state/door-fail-open.log` (hook_http's rule, inlined);
    returns `(path or None, this session already logged this cause)`."""
    from datetime import datetime, timezone
    from pathlib import Path

    try:
        override = os.environ.get("COORDINATOR_SETTINGS_HOME")
        new, legacy = Path.home() / ".agent-coordinator-settings", Path.home() / ".coordinator-claude-settings"
        if override and not (new.exists() and os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(str(legacy)))):
            home = Path(override)
        else:
            home = legacy if legacy.exists() and not new.exists() else new
        path = home / "state" / "door-fail-open.log"
        sid = "".join(str(session_id).split()) if session_id else ""
        key = "class=%s session=%s " % (cause, sid or "-")
        repeat = False
        if sid:
            try:
                with open(path, "rb") as fh:
                    fh.seek(0, 2)
                    fh.seek(max(0, fh.tell() - 16384))
                    repeat = key in fh.read().decode("utf-8", "replace")
            except OSError:
                repeat = False
        path.parent.mkdir(parents=True, exist_ok=True)
        line = "ts=%s op=hook leg=hook-run event=%s %sdetail=%s\n" % (
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "".join(str(event_name).split()),
            key,
            " ".join(str(detail).split()),
        )
        with open(path, "ab") as fh:
            fh.write(line.encode("utf-8"))
        return str(path), repeat
    except Exception:  # noqa: BLE001 -- a failed log write never changes the answer
        return None, False


def _submission_told(event: dict) -> "dict | None":
    """What the session is told about an unanswered engine-ask or bug-blitz submission, never a deny;
    None for any other call. The payload rule is `preuse_workflow_dispatch._submission_op`'s, inlined
    because the engine may not import."""
    tool_input = event.get("tool_input")
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return None
    if (
        event.get("hook_event_name") != "PreToolUse"
        or event.get("tool_name") != "Workflow"
        or not isinstance(tool_input, dict)
    ):
        return None
    name = tool_input.get("name")
    if not isinstance(name, str) or name.rsplit(":", 1)[-1] not in ("engine-ask", "bug-blitz"):
        return None
    if name.rsplit(":", 1)[-1] == "bug-blitz":
        reason = (
            "coordinator: the engine gave no answer for the bug-blitz submit; rows may be minted under "
            "state/scratch/bug-blitz - re-submit the identical call from the same session."
        )
    else:
        reason = (
            "coordinator: the engine gave no answer for the engine-ask submit; list recent runs under "
            "state/warp, then re-submit if none."
        )
    return {
        "systemMessage": reason,
        "suppressOutput": False,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": reason,
        },
    }


def _engine_down_pass(
    event_name: "str | None", detail: str, session_id: "str | None" = None, cause: str = "not_found"
) -> dict:
    """`hook_http.failure_response`'s shape, inlined because that module is what failed to import.
    An unreachable engine PASSES LOUDLY, never denies (coordinator-content-repo coordinator/docs/wiki/
    coordinator-tripwires/an-unreachable-engine-passes-loudly-never-denies.md). `systemMessage`
    states the cause plainly and names the log holding `detail`; `additionalContext` reaches
    the model except on a continuation event (a Stop context starts a new turn that fires the
    same failing hook again) and `SessionEnd` (`hook_http.EVENTS_REJECTING_HOOK_SPECIFIC_OUTPUT`)."""
    why, todo, label = _ENGINE_DOWN_TEXT[cause]
    where = os.environ.get("COORDINATOR_ENGINE_ROOT") or "the usual install locations"
    log, repeat = _engine_down_log(event_name, cause, detail, session_id)
    tail = " Details: %s." % log if log else ""
    if repeat:
        message = "coordinator: guard did not run again (%s).%s" % (label, tail)
    else:
        message = (
            "coordinator: guard did not run -- %s Nothing was blocked and your work is not "
            "affected; the check was skipped. %s%s"
            % (why % where if "%s" in why else why, todo, tail)
        )
    body: dict = {"systemMessage": message, "suppressOutput": False}
    if event_name != "SessionEnd" and event_name not in _CONTINUATION_EVENTS:
        body["hookSpecificOutput"] = {
            "hookEventName": event_name,
            "additionalContext": "A coordinator guard for %s did not run (%s).%s" % (event_name, label, tail),
        }
    return body


def _protected_delete_refusal(event: dict) -> "dict | None":
    """The door's deny envelope when a PreToolUse call no guard judged recursively deletes a protected
    directory, else None. The judge is loaded by file path from this script's own tree, because
    `coordinator_core` may not be importable here; without it the caller answers its "did not run" note."""
    if event.get("hook_event_name") != "PreToolUse" or "tool_name" not in event:
        return None
    try:
        import importlib.util

        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        spec = importlib.util.spec_from_file_location(
            "_hook_run_protected_rm_target", os.path.join(root, "coordinator_core", "protected_rm_target.py")
        )
        judge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(judge)
        reason = judge.native_refusal(event)
    except Exception:  # noqa: BLE001 -- no judge, no refusal: the note must still go out
        return None
    if not reason:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _read_check_all_names(args: "list[str]") -> "tuple[list[str], int]":
    if args and args[0].startswith("@"):
        path = args[0][1:]
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError as exc:
            sys.stderr.write("hook-run --check-all: could not read %r: %s\n" % (path, exc))
            return [], 3
    else:
        raw = _read_stdin()

    names = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(line)
    return names, 0


def _resolve_engine_identity() -> "tuple[str, str | None]":
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    root = require_dispatch_engine_on_path()
    from coordinator_core.engine_version import resolve_engine_sha

    sha = resolve_engine_sha()
    return root, sha


def _engine_identity_line(root: str, sha: "str | None") -> str:
    sha_display = sha[:12] if sha else "<unresolved>"
    return "hook-run --check-all: engine root %s (sha %s)" % (root, sha_display)


def _check_all(args: "list[str]") -> int:
    names, rc = _read_check_all_names(args)
    if rc:
        return rc

    try:
        root, sha = _resolve_engine_identity()
    except RuntimeError as exc:
        sys.stderr.write("hook-run --check-all: engine root unresolvable: %s\n" % exc)
        return 3
    except ImportError as exc:
        sys.stderr.write("hook-run --check-all: engine mirror unreachable: %s\n" % exc)
        return 3

    try:
        from coordinator_core.ops._registry_map import resolves
    except ImportError as exc:
        sys.stderr.write("hook-run --check-all: engine mirror unreachable: %s\n" % exc)
        sys.stderr.write(_engine_identity_line(root, sha) + "\n")
        return 3

    unresolved = []
    try:
        for name in names:
            if name not in _RETIRED_HOOK_OPS and (not name.startswith("hooks.") or not resolves(name)):
                unresolved.append(name)
    except Exception as exc:  # noqa: BLE001 -- probe failure is infrastructure (exit 3), not a finding
        sys.stderr.write("hook-run --check-all: probe failed: %s\n" % exc)
        sys.stderr.write(_engine_identity_line(root, sha) + "\n")
        return 3

    if unresolved:
        for name in unresolved:
            sys.stdout.write(name + "\n")
        sys.stderr.write(_engine_identity_line(root, sha) + "\n")
        return 2

    sys.stdout.write(
        "hook-run --check-all: %d name(s) resolved (registration only -- "
        "not a proof any op executes cleanly)\n" % len(names)
    )
    return 0


def _stdout_utf8() -> None:
    """The envelope is JSON that may carry non-cp1252 text; a console-code-page stdout would raise on
    write. A stdout without `reconfigure` (a test stub) is left alone."""
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


_WHEN_APPLIES_PREFIX = "--when-applies="

#: production_leg_ledger's RETIRED_HOOK_OPS and RETIRED_LEGS, inlined so both rules hold with no
#: engine import (test_hook_run_retired.py pins equality).
_RETIRED_HOOK_OPS = frozenset(
    "hooks." + name
    for name in (
        "em_submit_injection",
        "guard_doctrine_surface_bash_write",
        "guard_em_prefire_survey",
        "guard_host_subagent_bash_ban",
        "guard_host_subagent_bash_spawn_shapes",
        "guard_kira_verdict_routed",
        "guard_manufactured_blocker",
        "guard_python_syntax_on_write",
        "guard_repo_setup_claude_home_refusal",
        "guard_review_integrator_sidecar_intake",
        "guard_terminal_review",
        "nudge_em_code_dispatch",
        "nudge_em_turn_budget",
        "nudge_harness_directive_dispatch",
        "nudge_improvement_queue_write",
        "nudge_unrouted_sizing",
        "nudge_windows_subprocess_popup",
        "repin_cloud_engine_root",
        "session_heartbeat",
        "session_start_register_content_root_root",
        "stop_em_report_altitude",
    )
)
_RETIRED_BESIDE_SUBMIT = frozenset({"hooks.em_submit_injection"})
_RETIRED_LEGS = frozenset({"em-presubmit-advisory", "guard-corpus-first"})


def _is_submission(raw: bytes) -> "bool | None":
    """Whether `raw` is an engine-ask or bug-blitz submission; None when it cannot be read."""
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return _submission_told(event) is not None if isinstance(event, dict) else None


def _run_when_applies_command(rest: "list[str]", legs: "list[str]") -> int:
    """`--when-applies=<leg>[,<leg>...] -- <command...>`: starts the command (this image only runs
    where Python is already up, so no payload filter would save anything), inheriting stdin, stdout and
    stderr, and returns its exit code. Only when every leg is retired and the payload is readable and no
    submission does it start nothing and return 0. A missing `--`/command or a command that cannot start
    prints one stderr line and returns 1, never 2 (2 blocks the tool call)."""
    import subprocess

    if not rest or rest[0] != "--" or len(rest) < 2:
        sys.stderr.write("hook-run: --when-applies needs `-- <command>` after it\n")
        return 1

    def _descriptor_or_devnull(stream) -> int:
        try:
            return stream.fileno()
        except (AttributeError, OSError, ValueError):
            return subprocess.DEVNULL

    # trap: with CREATE_NO_WINDOW and no explicit handles, a Windows child gets none of our streams.
    streams: dict = {
        "stdin": 0,
        "stdout": _descriptor_or_devnull(sys.stdout),
        "stderr": _descriptor_or_devnull(sys.stderr),
    }
    if all(leg in _RETIRED_LEGS for leg in legs):
        raw = sys.stdin.buffer.read()
        if _is_submission(raw) is False:
            return 0
        del streams["stdin"]
        streams["input"] = raw
    try:
        sys.stdout.flush()
        done = subprocess.run(rest[1:], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **streams)
    except OSError as exc:
        sys.stderr.write("hook-run: --when-applies command could not start: %s\n" % exc)
        return 1
    return done.returncode


def main(argv: "list[str] | None" = None) -> int:
    _stdout_utf8()
    args = sys.argv[1:] if argv is None else argv[1:]
    if args and args[0] == "--check-all":
        return _check_all(args[1:])
    if args == [_ENGINE_ASK_FLAG]:
        return _engine_ask_child()
    advisory = False
    while args and args[0] in ("--advisory", "--stdin-hook"):
        advisory = advisory or args[0] == "--advisory"
        args = args[1:]
    if args and args[0].startswith(_WHEN_APPLIES_PREFIX):
        return _run_when_applies_command(args[1:], args[0][len(_WHEN_APPLIES_PREFIX):].split(","))
    if not args or not args[0].startswith("hooks."):
        sys.stderr.write(
            "hook-run: refuses op %r -- only \"hooks.<name>\" ops are servable "
            "through this door.\n" % (args[0] if args else None)
        )
        return 0 if advisory else 2

    if args[0] == _STATUS_LINE_OP:
        return _status_line()

    if args[0] == _FOREIGN_HOOK_OP:
        return _run_foreign(args[1:], advisory)

    if args[0] in _RETIRED_HOOK_OPS:
        # No op answers a retired name, so a submission carried by one is told here (not beside its own
        # submit op), and a protected delete is refused here.
        event = _read_event(_read_stdin())
        told = None if args[0] in _RETIRED_BESIDE_SUBMIT else _submission_told(event)
        told = told or _protected_delete_refusal(event)
        if told is not None:
            sys.stdout.write(json.dumps(told) + "\n")
        return 0

    # The marker must reach the dispatched op (remote_engine.fallback refuses in hook context), but an
    # in-process caller (tests) must not inherit it, so it is set for this call and restored after.
    prior = os.environ.get("COORDINATOR_HOOK_CONTEXT")
    os.environ["COORDINATOR_HOOK_CONTEXT"] = "1"
    try:
        return _serve(args[0], advisory)
    finally:
        if prior is None:
            os.environ.pop("COORDINATOR_HOOK_CONTEXT", None)
        else:
            os.environ["COORDINATOR_HOOK_CONTEXT"] = prior


_FOREIGN_HOOK_OP = "hooks.foreign_hook"
_STATUS_LINE_OP = "hooks.status_line"


def _status_line() -> int:
    """The status line for a hooks module: the `statusline` entrypoint's own render of this stdin,
    loaded the way `invoke.from_argv` loads it for `statusline.exe`, so the engine holds one copy and
    the module needs no process per refresh. Exit 1, printing nothing, when the operator has a command
    of their own in `statusline-inner.json`: that one needs its own process. `columns` in the payload
    stands for the COLUMNS a status-line command is started with.

    invariant: sys.stdin and os.environ are changed for one render. A warm caller is a pool worker,
    which holds one request at a time (`invoke_from_argv._ENTRYPOINT_CWD_LOCK`), and is already
    inside `_run_entrypoint` -- calling that again would deadlock on the same lock."""
    # A cold run is the launcher's fallback with no engine answering: it has already cost a Python
    # start, so it says nothing and the module waits before asking again.
    if os.environ.get("COORDINATOR_SERVED_ENTRYPOINT") != "hook-run":
        return 1
    import io

    import lib  # noqa: F401 -- puts bin/lib on sys.path
    from cc_invoke import require_dispatch_engine_on_path

    require_dispatch_engine_on_path()
    from coordinator_core.ops import invoke_from_argv as served

    main_fn = served._load_entrypoint_main(served._resolve_entrypoint_script("statusline"), "statusline")
    if main_fn.__globals__["_inner_command"]() is not None:
        return 1
    raw = _read_stdin_bytes()
    try:
        columns = json.loads(raw).get("columns")
    except (ValueError, AttributeError):
        columns = None
    prior_stdin, prior_columns = sys.stdin, os.environ.get("COLUMNS")
    sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    if isinstance(columns, int):
        os.environ["COLUMNS"] = str(columns)
    try:
        return main_fn(["claude"])
    finally:
        sys.stdin = prior_stdin
        if prior_columns is None:
            os.environ.pop("COLUMNS", None)
        else:
            os.environ["COLUMNS"] = prior_columns


def _which_on_path(name: str) -> "str | None":
    """`name` as a hook's shell finds it: PATH only, never the working directory unless PATH names it.
    A name with a separator is taken as a path, and returned as written when no file completes it.
    Windows: a path is tried as written and with each PATHEXT ending. A bare name is tried on PATH as
    written and with `.exe` only, so a `.cmd` or `.bat` never wins over a program the hook's shell
    would run. A name with no dot tries `.exe` first."""
    base = name.replace("\\", "/").rpartition("/")[2] if os.name == "nt" else name
    suffixes = ["",]
    if os.name == "nt":
        suffixes = ["", ".exe"] if "." in base else [".exe", ""]
    if "/" in name or os.sep in name:
        if os.name == "nt":
            suffixes += [e for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
        return next((name + s for s in suffixes if os.path.isfile(name + s)), name)
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        for suffix in suffixes if folder else ():
            found = os.path.join(folder.strip('"'), name + suffix)
            if os.path.isfile(found) and (os.name == "nt" or os.access(found, os.X_OK)):
                return found
    return None


def _default_interpreter() -> str:
    """`python3`, else `python`, from PATH, passing over the Windows store stubs; else this one."""
    for name in ("python3", "python"):
        found = _which_on_path(name)
        if found and "\\windowsapps\\" not in found.lower():
            return found
    return sys.executable


def _write_bytes(stream, data: bytes) -> None:
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        stream.write(data.decode("utf-8", "replace"))
        return
    stream.flush()
    buffer.write(data)
    buffer.flush()


_REPEATABLE_WORD = "--repeatable"
# After a refusal the rest get until this long after the launcher started, or LAST, if later.
_GUARD_ALL_SECS = 2.0
_GUARD_LAST_SECS = 0.1
_MERGE_DEPTH_MAX = 200
_CONTEXT_EVENTS = frozenset({"UserPromptSubmit", "SessionStart"})


class _Raw(str):
    pass


def _merge_object(out: bytes) -> "dict | None":
    try:
        # trap: a script on Windows writes in the box's code page; the host reads that as replaced, and refuses.
        text = out.decode("utf-8", "replace")
        if text.startswith("\ufeff"):
            text = text[1:]
        answer = json.loads(text, parse_int=_Raw, parse_float=_Raw, parse_constant=_Raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(answer, dict):
        return None
    pending = [(answer, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > _MERGE_DEPTH_MAX:
            return None
        if isinstance(value, (dict, list)):
            pending.extend((item, depth + 1) for item in (value.values() if isinstance(value, dict) else value))
    return answer


def _merge_text(text: str) -> str:
    # trap: a lone surrogate is three U+FFFD, as the native launchers write its three bytes.
    import re

    return json.dumps(re.sub("[\ud800-\udfff]", "\ufffd" * 3, text), ensure_ascii=False)


def _merge_write(value: object) -> str:
    # invariant: byte for byte what the native launchers' merge writes; numbers keep their text.
    if isinstance(value, _Raw):
        return str(value)
    if isinstance(value, str):
        return _merge_text(value)
    if isinstance(value, dict):
        return "{%s}" % ",".join("%s:%s" % (_merge_text(k), _merge_write(v)) for k, v in value.items())
    if isinstance(value, list):
        return "[%s]" % ",".join(map(_merge_write, value))
    return json.dumps(value)


def _merge_line(buffer: bytearray, data: bytes) -> None:
    if not data:
        return
    if buffer and not buffer.endswith(b"\n"):
        buffer += b"\n"
    buffer += data


def _merge_field(buffer: bytearray, value) -> None:
    if isinstance(value, str) and not isinstance(value, _Raw):
        _merge_line(buffer, value.encode("utf-8", "surrogatepass"))


def _merge_piece(buffer: bytearray, data: bytes) -> None:
    _merge_line(buffer, data.rstrip(b"\r\n"))


def _member(value: object, key: str) -> object:
    return value.get(key) if isinstance(value, dict) else None


def _merge_blocks(answer: dict) -> bool:
    specific = answer.get("hookSpecificOutput")
    return (
        answer.get("decision") == "block"
        or answer.get("continue") is False
        or _member(specific, "permissionDecision") == "deny"
        or _member(_member(specific, "decision"), "behavior") == "deny"
    )


def _merge_answer_pieces(answer: dict, context: bytearray, message: bytearray) -> None:
    for buffer, value in (
        (context, _member(answer.get("hookSpecificOutput"), "additionalContext")),
        (message, answer.get("systemMessage")),
    ):
        if isinstance(value, str) and not isinstance(value, _Raw):
            _merge_piece(buffer, value.encode("utf-8", "surrogatepass"))


def _merge_reasons(err: bytearray, answer: dict) -> None:
    specific = answer.get("hookSpecificOutput")
    decision = _member(specific, "decision")
    if _member(specific, "permissionDecision") == "deny":
        _merge_field(err, _member(specific, "permissionDecisionReason"))
    if answer.get("decision") == "block":
        _merge_field(err, answer.get("reason"))
    if answer.get("continue") is False:
        _merge_field(err, answer.get("stopReason"))
    if _member(decision, "behavior") == "deny":
        _merge_field(err, _member(decision, "message"))


def _merge_specific(base: dict, other: dict) -> None:
    decides = "permissionDecision" in other
    wins = decides and (
        "permissionDecision" not in base
        or (other["permissionDecision"] == "ask" and base["permissionDecision"] == "allow")
    )
    if wins:
        base.pop("permissionDecisionReason", None)
    for key, value in other.items():
        if decides and key in ("permissionDecision", "permissionDecisionReason"):
            take = wins
        else:
            take = key == "updatedInput" or key not in base
        if take:
            base[key] = value


def _merge_answers(base: dict, other: dict) -> None:
    for key, value in other.items():
        if key not in base:
            base[key] = value
        elif key == "hookSpecificOutput" and isinstance(base[key], dict) and isinstance(value, dict):
            _merge_specific(base[key], value)


def _merge_parts(event: str, parts: "list[tuple[int, bytes, bytes]]") -> "tuple[int, bytes, bytes]":
    # invariant: same bytes as the native launchers' `door_hook_merge` for the same parts.
    if len(parts) == 1:
        return parts[0]
    answers = [_merge_object(out) if code == 0 else None for code, out, _ in parts]
    winner = next(
        (
            i
            for i, ((code, _, _), answer) in enumerate(zip(parts, answers))
            if code == 2 or (answer is not None and _merge_blocks(answer))
        ),
        None,
    )
    out, err = bytearray(), bytearray()
    if winner is not None and parts[winner][0] == 2:
        _merge_line(err, parts[winner][2])
        for i, ((_, said, complaint), answer) in enumerate(zip(parts, answers)):
            if i == winner:
                continue
            if answer is None:
                _merge_line(err, said)
            else:
                _merge_field(err, _member(answer.get("hookSpecificOutput"), "additionalContext"))
                _merge_field(err, answer.get("systemMessage"))
                _merge_reasons(err, answer)
            _merge_line(err, complaint)
        return 2, bytes(out), bytes(err)

    first = winner if winner is not None else next((i for i, a in enumerate(answers) if a is not None), None)
    base = None if first is None else answers[first]
    code = parts[winner or 0][0]
    if winner is None and any(part[0] == 0 for part in parts):
        code = 0
    context, message = bytearray(), bytearray()
    if winner is not None:
        _merge_answer_pieces(base, context, message)
        _merge_line(err, parts[winner][2])
    for i, ((part_code, said, complaint), answer) in enumerate(zip(parts, answers)):
        if i == winner:
            continue
        if answer is not None:
            _merge_answer_pieces(answer, context, message)
        elif part_code != 0 or (base is not None and event not in _CONTEXT_EVENTS):
            _merge_line(err, said)
        elif base is not None:
            _merge_piece(context, said)
        else:
            _merge_line(out, said)
        _merge_line(err, complaint)
    if base is None:
        return code, bytes(out), bytes(err)

    if winner is None:
        for i, answer in enumerate(answers):
            if i != first and answer is not None:
                _merge_answers(base, answer)
    if context:
        specific = base.get("hookSpecificOutput")
        if not isinstance(specific, dict):
            specific = base["hookSpecificOutput"] = {"hookEventName": event}
        specific["additionalContext"] = context.decode("utf-8", "surrogatepass")
    if message:
        base["systemMessage"] = message.decode("utf-8", "surrogatepass")
    out += _merge_write(base).encode("utf-8") + b"\n"
    return code, bytes(out), bytes(err)


def _refuses(part: "tuple[int, bytes, bytes]") -> bool:
    code, out, _ = part
    answer = _merge_object(out) if code == 0 else None
    return code == 2 or (answer is not None and _merge_blocks(answer))


def _run_several(scripts: "list[str]") -> int:
    # invariant: a script that cannot be started makes the call exit 1 unless a sibling refuses, never 0.
    import queue
    import subprocess
    import tempfile
    import threading
    import time

    launched = time.monotonic()
    raw = _read_stdin_bytes()
    interpreter = _default_interpreter()
    parts: "list" = [None] * len(scripts)
    running: dict = {}
    ended: "queue.SimpleQueue[int]" = queue.SimpleQueue()
    failed = False

    def note(script: str, what: str) -> "tuple[int, bytes, bytes]":
        return 1, b"", ("hook-run: hook %s %s\n" % (script, what)).encode("utf-8", "replace")

    def await_end(i: int, child: "subprocess.Popen[bytes]") -> None:
        child.wait()
        ended.put(i)

    for i, script in enumerate(scripts):
        try:
            out, err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
            with tempfile.TemporaryFile() as stdin:
                stdin.write(raw)
                stdin.seek(0)
                child = subprocess.Popen(
                    [interpreter, script],
                    stdin=stdin,
                    stdout=out,
                    stderr=err,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            running[i] = child, out, err
        except OSError as exc:
            failed = True
            parts[i] = note(script, "could not be started: %s" % type(exc).__name__)
            continue
        try:
            threading.Thread(target=await_end, args=(i, child), daemon=True).start()
        except RuntimeError:  # the box is out of threads
            await_end(i, child)

    deadline = None
    while running:
        try:
            i = ended.get(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        child, out, err = running.pop(i)
        out.seek(0)
        err.seek(0)
        parts[i] = child.returncode, out.read(), err.read()
        if deadline is None and _refuses(parts[i]):
            deadline = max(launched + _GUARD_ALL_SECS, time.monotonic() + _GUARD_LAST_SECS)
    for i, (child, _, _) in running.items():
        child.kill()
        child.wait()
        parts[i] = note(scripts[i], "was cut short after a refusal")

    try:
        event = json.loads(raw).get("hook_event_name")
    except (ValueError, AttributeError, RecursionError):
        event = None
    code, out, err = _merge_parts(event if isinstance(event, str) else "", parts)
    if failed and not any(map(_refuses, parts)):
        code = 1
    _write_bytes(sys.stdout, out)
    _write_bytes(sys.stderr, err)
    return code


def _run_foreign(words: "list[str]", advisory: bool = False) -> int:
    """`hooks.foreign_hook <script>` or `-- <interpreter> <script> [args]`: starts the command under
    this process's environment and returns its stdout, stderr and exit code. `<a.py> <b.py> ...
    --repeatable`, without --advisory, runs every script and merges their answers (`_merge_parts`);
    otherwise only the first path runs. No engine is used and no time limit is set: the harness stops
    the hook at its registration's timeout."""
    import shutil
    import subprocess

    if not advisory and len(words) > 2 and words[-1] == _REPEATABLE_WORD:
        scripts = words[:-1]
        if all(w.lower().endswith(".py") and not w.startswith("-") for w in scripts):
            return _run_several(scripts)

    if words and words[0] == "--":
        if len(words) < 2:
            sys.stderr.write("hook-run: %s needs `-- <interpreter> <script>`\n" % _FOREIGN_HOOK_OP)
            return 1
        interpreter = _which_on_path(words[1])
        if interpreter is None:
            sys.stderr.write("hook-run: %s: command not found\n" % words[1])
            return 127
        script, command = words[1], [interpreter, *words[2:]]
    elif words:
        script, command = words[0], [_default_interpreter(), words[0]]
    else:
        sys.stderr.write("hook-run: %s needs a script path\n" % _FOREIGN_HOOK_OP)
        return 1
    try:
        done = subprocess.run(
            command,
            input=_read_stdin_bytes(),
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        sys.stderr.write("hook-run: hook %s could not be started: %s\n" % (script, type(exc).__name__))
        return 1
    _write_bytes(sys.stdout, done.stdout)
    _write_bytes(sys.stderr, done.stderr)
    return done.returncode


def _serve(op_name: str, advisory: bool) -> int:
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
        from coordinator_core.ipc import HookDispatchError, dispatch_from_hook
        from coordinator_core.op_scopes import WORKTREE_SCOPED_OPS
        from coordinator_core.git.repo_root import show_toplevel
        from coordinator_core.warm.hook_http import (
            FORWARDED_ENV_NAMES,
            is_blocking_event,
            payload_from_event,
            unreachable_response,
        )
    except Exception as exc:  # noqa: BLE001 -- a half-written engine raises anything, e.g. SyntaxError
        detail = "%s: %s" % (type(exc).__name__, exc)
        sys.stderr.write("hook-run: %s: engine unreachable (%s)\n" % (op_name, detail))
        down_event = _read_event(_read_stdin())
        told = _submission_told(down_event)
        if advisory and told is None:
            return 0
        sid = down_event.get("session_id")
        down = told or _protected_delete_refusal(down_event) or _engine_down_pass(
            down_event.get("hook_event_name"),
            detail,
            sid if isinstance(sid, str) else None,
            "not_found" if isinstance(exc, RuntimeError) else "broken",
        )
        sys.stdout.write(json.dumps(down))
        sys.stdout.write("\n")
        return 0

    raw = _read_stdin()
    if op_name == "hooks.dispatch_event" and _is_cut_submission(raw):
        # Advice, not a deny: only deny-registry guards may deny.
        body = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": _CUT_SUBMISSION_TEXT}}
        sys.stdout.write(json.dumps(body))
        sys.stdout.write("\n")
        sys.stdout.flush()
        _ask_for_the_engine_back()
        return 0
    event = _read_event(raw)
    event_name = event.get("hook_event_name")
    if not isinstance(event.get("env"), dict):
        event = {**event, "env": dict(os.environ)}
    params = {"payload": payload_from_event(event, FORWARDED_ENV_NAMES)}

    # A worktree-scoped op REQUIRES `_origin_worktree` and refuses (-32602)
    # without it; `coordinator_core/invoke/__main__.py` injects it for the
    # cold path, so this door must too or it fails open instead of running.
    #
    # NEGATIVE SPEC: `show_toplevel` WALKS ONLY, never spawns -- a spawn here
    # would be break-class on a PreToolUse hot path. Inject ONLY for ops in
    # `WORKTREE_SCOPED_OPS` (that set's parity-check contract clause (1)) --
    # never stamp a central/none-scoped op. An unresolvable worktree passes
    # None, which `dispatch_from_hook` omits rather than carrying as "".
    # The origin resolves through the event cwd, CLAUDE_PROJECT_DIR and the process cwd, in that
    # order, and never through this door's own repo: an event from outside any git worktree must not
    # be judged by the engine repo's guards. With none resolvable the door emits {} (a stderr note
    # only), or the protected-delete refusal, and never dispatches. That answer is NOT production
    # parity for a none-scoped op such as hooks.dispatch_event, which needs no origin and so is never
    # gated here.
    origin_worktree = None
    if op_name in WORKTREE_SCOPED_OPS:
        event_cwd = event.get("cwd")
        candidates = []
        if isinstance(event_cwd, str) and event_cwd:
            candidates.append(event_cwd)
        project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
        if project_dir:
            candidates.append(project_dir)
        try:
            candidates.append(os.getcwd())
        except OSError:
            pass
        for candidate in candidates:
            origin_worktree = show_toplevel(candidate)
            if origin_worktree:
                break
        if not origin_worktree:
            msg = "no origin worktree resolvable: no git worktree encloses the event cwd, CLAUDE_PROJECT_DIR or the process cwd"
            sys.stderr.write("hook-run: %s: %s\n" % (op_name, msg))
            told = _submission_told(event)
            if advisory and told is None:
                return 0
            sys.stdout.write(json.dumps(told or _protected_delete_refusal(event) or {}))
            sys.stdout.write("\n")
            return 0

    try:
        result = dispatch_from_hook(op_name, params, origin_worktree=origin_worktree)
    except Exception as exc:  # noqa: BLE001 -- whatever stopped the guard, a protected delete is refused
        detail = str(exc) if isinstance(exc, HookDispatchError) else "%s: %s" % (type(exc).__name__, exc)
        sys.stderr.write("hook-run: %s: %s\n" % (op_name, detail))
        told = _submission_told(event)
        if advisory and told is None:
            return 0
        _ = is_blocking_event(event_name)
        sid = event.get("session_id")
        sys.stdout.write(
            json.dumps(
                told
                or _protected_delete_refusal(event)
                or unreachable_response(event_name, detail, session_id=sid if isinstance(sid, str) else None)
            )
        )
        sys.stdout.write("\n")
        return 0
    # trap: imported here, not with the engine imports above: an engine older than this launcher has no
    # `render_stdout`, and a miss up there would skip every guard.
    try:
        from coordinator_core._hook_envelope import render_stdout
    except ImportError:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        sys.stdout.write(render_stdout(result, event_name))
    sys.stdout.flush()
    _ask_for_the_engine_back()
    return 0


_AS_PROCESS_ENTRY = False


_ENGINE_ASK_FLAG = "--engine-ask"


def _hand_the_ask_to_a_detached_process() -> None:
    """external-constraint: where os.fork is absent the door waits for this process to exit, so the ask
    runs in a detached child started after the verdict flush; a failed spawn is logged and passes."""
    try:
        import coordinator_core
        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

        root = os.path.dirname(os.path.dirname(os.path.abspath(coordinator_core.__file__)))
        spawn_detached(root, os.path.abspath(__file__), [_ENGINE_ASK_FLAG])
    except Exception as exc:  # noqa: BLE001 -- a written verdict never fails on its follow-up
        _engine_down_log(None, "engine_ask_spawn", "%s: %s" % (type(exc).__name__, exc), None)


_LIVE_ENGINE_PROBE_DEADLINE_SECS = 0.25


def _engine_is_live() -> bool:
    """True only when the recorded engine endpoint, under its recorded token (this build's), answers a
    real ping inside the deadline; any miss, error, token mismatch or silence is False.

    trap: `breadcrumb._pipe_is_alive` is not this check (True on a timeout or error, and for an engine
    that accepts but never answers), and a ping under a foreign token evicts the server it reaches."""
    try:
        from coordinator_core.warm import breadcrumb, client

        record = breadcrumb.read_breadcrumb()
        endpoint = record.get("pipe") if isinstance(record, dict) else None
        if not isinstance(endpoint, str) or not endpoint:
            return False
        token = breadcrumb.endpoint_token(endpoint)
        if token != client.engine_token():
            return False
        return breadcrumb.endpoint_answers_request(
            endpoint, token, deadline_secs=_LIVE_ENGINE_PROBE_DEADLINE_SECS
        )
    except Exception:  # noqa: BLE001 -- an unprovable engine is not live: the ask brings it back
        return False


def _release_the_caller() -> bool:
    """invariant: the verdict is already on stdout. True when no ask is needed (a live engine) or the ask
    now runs elsewhere (a Windows detached process); False when the caller runs it: an in-process caller,
    or the forked detached child (the parent exits here, so the door reads stdout to EOF and reaps it
    inside the hook deadline)."""
    if not _AS_PROCESS_ENTRY:
        return False
    if _engine_is_live():
        return True
    if not hasattr(os, "fork"):
        sys.stdout.flush()
        sys.stderr.flush()
        _hand_the_ask_to_a_detached_process()
        return True
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            forked = os.fork()
        if forked:
            os._exit(0)
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.closerange(3, null)
        os.closerange(null + 1, 4096)
    except OSError:
        pass
    return False


def _ask_for_the_engine_back() -> None:
    if os.environ.get("COORDINATOR_EXECUTION_ROUTE") == "warm_server":
        return
    if _release_the_caller():
        return
    _ask_the_engine()


def _engine_ask_child() -> int:
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
    except (RuntimeError, ImportError):
        return 0
    _ask_the_engine()
    return 0


def _ask_the_engine() -> None:
    try:
        from coordinator_core.warm.client import try_warm_dispatch

        try_warm_dispatch({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
    except Exception:  # noqa: BLE001 -- see docstring: never fail a written verdict
        pass


if __name__ == "__main__":
    _AS_PROCESS_ENTRY = True
    sys.exit(main())
