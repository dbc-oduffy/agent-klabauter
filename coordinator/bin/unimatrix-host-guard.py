#!/usr/bin/env python3
"""Never-fail client for the Klabauter host-hook shim (Codex, agy, grok, muse and mistral PreToolUse guard).

guard() imports coordinator_core.host_hooks.shim from the engine root into this interpreter and runs
shim.run(host, stdin) on a daemon thread joined at one wall, so import, the warm-socket dial, the shim's
engine-free backstop and telemetry are bounded and no second interpreter starts. On a miss,
the in-process backstop and the closed list of irreversible commands decide the degraded answer.
Only a confirmed late or lost worker also triggers the unjudged work-loss check. agy retains
its existing extra checks. The other shell calls receive a notice.
When the closed list itself cannot be loaded in time, the text check here answers in its place. It refuses in
doubt: a wrong refusal costs one more try, a wrong allow costs the work. With the engine down or crashed
(_ENGINE_DOWN) `git reset --hard` and `git clean -f` pass it: they may be the repair, and a retry could not lift a
refusal.
A Codex bare {} is state "neutral-unknown": the shim cannot yet tell a real neutral verdict from a warm miss
or caught error, except when its evaluation names a guard in EVALUATED_ALLOW_GUARDS (a branch create), which is
state "evaluated-allow". Only a verified deny (or valid agy answer) is "engine"; "degraded", "neutral-unknown"
and "evaluated-allow" never satisfy an enforcement check. A cold or unreachable warm engine is answered by the shim itself and
recorded in warm/degrade.jsonl, not in this module's log.

Every degrade appends one record {ts, host, cause, budget_secs, cpu_secs} to degrade_log_path(); cpu_secs is the
process CPU the guard spent. An import_error or run_error record also carries exc_type and, for a missing module,
exc_module. A write failure never alters the answer. The log is append-only and unrotated; the
A7 reader owns truncation.

Every Codex verdict appends one {ts, host, kind: "evaluated-allow"|"evaluated-deny", verdict: allow|advisory|deny,
route: warm|cold|unreported, guards_evaluated, verdicts: [{guard, verdict}] in run order, chain: full|backstop-only (reach only), backstop_class: bool}
row to host-guard-allows.jsonl beside it, from the shim's take_evaluation(); an engine without that accessor is
"unreported". A degrade appends none there.

CLI: unimatrix-host-guard.py --host codex|agy|grok|muse|mistral [--engine-root PATH]
  `vibe` is another name for mistral; any other name degrades with cause "unknown_host".
  stdin: one hook payload. stdout: exactly one JSON line. stderr: `state`. Exit 0 always.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

HOOK = "unimatrix-host-guard"
NEUTRAL = {"agy": {"decision": "allow"}, "codex": {}, "grok": {}, "muse": {}, "mistral": {}}
HOST_ALIASES = {"vibe": "mistral"}
NEUTRAL_UNKNOWN = "neutral-unknown"
EVALUATED_ALLOW = "evaluated-allow"
EVALUATED_ALLOW_GUARDS = frozenset({"block-noncanonical-branch-creation"})
DEFAULT_BUDGET_SECS = 0.5
DEGRADE_LOG_NAME = "host-guard-degrades.jsonl"
DEGRADE_LOG_MAX_BYTES = 16 * 1024 * 1024
ALLOW_LOG_NAME = "host-guard-allows.jsonl"
ALLOW_LOG_MAX_BYTES = 1_000_000
CLASSIFY_WALL_SECS = 0.25


def _neutral(host):
    return dict(NEUTRAL.get(host, {}))


def _answering_host(host, stdin_text):
    """The host in NEUTRAL to answer as. A name not known here gets the one whose call it sent: agy's has `toolCall`,
    vibe's the event `pre_tool`, any other is Claude-shaped, whose widest tool names grok's adapter reads. No exit code
    stands in for that choice: vibe and agy do not read exit 2 as a refusal with a reason."""
    host = HOST_ALIASES.get(host, host)
    if host in NEUTRAL:
        return host
    payload = _parse_single_object(stdin_text or "")
    payload = payload if isinstance(payload, dict) else {}
    return "agy" if "toolCall" in payload else "mistral" if payload.get("hook_event_name") == "pre_tool" else "grok"


def _place_engine_root(engine_root):
    lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    from cc_invoke import place_engine_root_on_path

    place_engine_root_on_path(str(engine_root))


def _load_shim(engine_root):
    """Import coordinator_core.host_hooks.shim with engine_root first on sys.path. Test seam."""
    _place_engine_root(engine_root)
    from coordinator_core.host_hooks import shim
    return shim


def _load_backstop(engine_root):
    """Import separately from the closed list. Test seam for a missing or stalled classifier."""
    from coordinator_core.host_hooks import backstop

    return backstop


CODEX_DENY_KEYS = {"hookEventName", "permissionDecision", "permissionDecisionReason"}


def _is_codex_deny(obj):
    """True only for the exact nested PreToolUse deny: {"hookSpecificOutput": {event, "deny", reason}}."""
    if not isinstance(obj, dict) or set(obj) != {"hookSpecificOutput"}:
        return False
    inner = obj["hookSpecificOutput"]
    return (isinstance(inner, dict) and set(inner) == CODEX_DENY_KEYS
            and inner["hookEventName"] == "PreToolUse" and inner["permissionDecision"] == "deny"
            and isinstance(inner["permissionDecisionReason"], str))


CODEX_ADVISORY_KEYS = {"hookEventName", "permissionDecision", "additionalContext"}


def _is_codex_advisory(obj):
    """True for the nested PreToolUse advisory {event[, allow|ask], non-empty additionalContext}; never a deny."""
    if not isinstance(obj, dict) or set(obj) != {"hookSpecificOutput"}:
        return False
    inner = obj["hookSpecificOutput"]
    return (isinstance(inner, dict) and {"hookEventName", "additionalContext"} <= set(inner)
            and set(inner) <= CODEX_ADVISORY_KEYS and inner["hookEventName"] == "PreToolUse"
            and inner.get("permissionDecision", "allow") in ("allow", "ask")
            and isinstance(inner["additionalContext"], str) and bool(inner["additionalContext"]))


GROK_PERMISSION_DECISIONS = ("allow", "deny", "ask")
GROK_INNER_KEYS = CODEX_DENY_KEYS | {"additionalContext"}


def _is_grok_decision(obj):
    """True for {} or the nested PreToolUse answer {"hookSpecificOutput": {event, decision[, reason][, additionalContext]}}."""
    if obj == {}:
        return True
    if not isinstance(obj, dict) or set(obj) != {"hookSpecificOutput"}:
        return False
    inner = obj["hookSpecificOutput"]
    return (isinstance(inner, dict) and {"hookEventName", "permissionDecision"} <= set(inner)
            and set(inner) <= GROK_INNER_KEYS and inner["hookEventName"] == "PreToolUse"
            and inner["permissionDecision"] in GROK_PERMISSION_DECISIONS
            and isinstance(inner.get("permissionDecisionReason", ""), str)
            and isinstance(inner.get("additionalContext", ""), str))


def _valid_answer(host, obj) -> bool:
    if not isinstance(obj, dict):
        return False
    if host == "agy":
        return obj.get("decision") in ("deny", "ask", "allow")
    if host in ("grok", "muse"):
        return _is_grok_decision(obj) or _is_codex_advisory(obj)
    if host == "mistral":
        return obj == {} or obj.get("decision") in ("deny", "allow")
    return obj == {} or _is_codex_deny(obj) or _is_codex_advisory(obj)


def _parse_single_object(text):
    """The one JSON object in `text`, or None for empty, partial, invalid or multi-value text."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _hook_roots() -> object:
    """_unimatrix.hook_roots, importable beside this script however it was loaded."""
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import _unimatrix.hook_roots as hook_roots
    return hook_roots


def _resolve_engine_root(explicit) -> tuple:
    """(engine root, None) from an old --engine-root while it exists, else the registry; (explicit, error text) on a miss."""
    try:
        return str(_hook_roots().effective_engine_root(__file__, explicit)), None
    except Exception as exc:
        return explicit, f"{type(exc).__name__}: {exc}"


def degrade_log_path() -> Path:
    """<settings home>/host-hooks/host-guard-degrades.jsonl; COORDINATOR_SETTINGS_HOME overrides the home, else the script's installed home."""
    if not os.environ.get("COORDINATOR_SETTINGS_HOME"):
        try:
            installed = _hook_roots().installed_settings_home(__file__)
        except Exception:
            installed = None
        if installed:
            return installed / "host-hooks" / DEGRADE_LOG_NAME
    env, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        home = new if stale else Path(env)
    else:
        home = legacy if legacy.exists() and not new.exists() else new
    return home / "host-hooks" / DEGRADE_LOG_NAME


def _exc_detail(exc):
    """{exc_type, exc_module?} naming a caught exception; exc_module is ModuleNotFoundError.name when present."""
    detail = {"exc_type": type(exc).__name__}
    name = exc.name if isinstance(exc, ImportError) else None
    if isinstance(name, str) and name:
        detail["exc_module"] = name
    return detail


def _append_record(path, rec) -> None:
    """Append `rec` as one JSON line in a single O_APPEND write, so concurrent hook processes never split a record."""
    data = (json.dumps(rec) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    lock_fd = None
    try:
        if os.name == "nt":  # trap: the CRT's O_APPEND seeks then writes, so Windows needs a sidecar byte lock
            import msvcrt
            lock_fd = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT | os.O_BINARY, 0o644)
            deadline = time.monotonic() + 1.0
            while True:
                try:
                    os.lseek(lock_fd, 0, os.SEEK_SET)
                    msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.005)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
        if lock_fd is not None:
            os.close(lock_fd)  # closing the handle releases the byte lock


def _record_degrade(host, cause, budget_secs, cpu_secs, verdict=None, unchecked=None, detail=None) -> None:
    """Append one JSON line naming why the guard degraded (rotating past DEGRADE_LOG_MAX_BYTES); never raises."""
    try:
        path = degrade_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError, TimeoutError, ImportError):
            if path.stat().st_size >= DEGRADE_LOG_MAX_BYTES:
                from coordinator_core.locked_write import LockTimeout, held_lock

                try:
                    with held_lock(path, lock_dir=path.parent, timeout=0.05, holder_label="host-guard-degrades"):
                        if path.stat().st_size >= DEGRADE_LOG_MAX_BYTES:
                            path.replace(path.with_suffix(".jsonl.1"))
                except LockTimeout:
                    pass
        rec = {"ts": round(time.time(), 3), "host": host, "cause": cause, "budget_secs": budget_secs,
               "cpu_secs": cpu_secs}
        if detail:
            rec.update(detail)
        if verdict:
            rec["verdict"] = verdict
        if unchecked:
            rec["unchecked"] = unchecked
        _append_record(path, rec)
    except Exception:
        pass


def _record_allow(host, evaluation, answer=None) -> None:
    """Append one evaluation row beside the degrade log; never raises.
    `evaluation` is the shim's take_evaluation() result; absent or malformed (an engine without the accessor) is
    route "unreported" with no guards. `answer` classifies the row: a Codex deny is kind "evaluated-deny", an
    advisory verdict "advisory", else "allow". Read by tests/test_host_guard_cold_process_budget.py. One row per
    Codex verdict, with one previous log generation retained."""
    try:
        route, guards, verdicts, chain, backstop_class = "unreported", [], [], None, None
        if (isinstance(evaluation, dict) and evaluation.get("route") in ("warm", "cold")
                and isinstance(evaluation.get("guards_evaluated"), list)):
            route, guards = evaluation["route"], [str(g) for g in evaluation["guards_evaluated"]]
            raw = evaluation.get("verdicts")
            if isinstance(raw, list):
                verdicts = [{"guard": str(v.get("guard")), "verdict": str(v.get("verdict"))}
                            for v in raw if isinstance(v, dict)]
            chain = evaluation.get("chain") if evaluation.get("chain") in ("full", "backstop-only") else None
            backstop_class = evaluation.get("backstop_class") if isinstance(evaluation.get("backstop_class"), bool) else None
        verdict = "deny" if _is_codex_deny(answer) else "advisory" if _is_codex_advisory(answer) else "allow"
        path = degrade_log_path().parent / ALLOW_LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": round(time.time(), 3), "host": host,
               "kind": "evaluated-deny" if verdict == "deny" else "evaluated-allow", "verdict": verdict,
               "route": route, "guards_evaluated": guards, "verdicts": verdicts, "chain": chain,
               "backstop_class": backstop_class}
        with contextlib.suppress(OSError, TimeoutError, ImportError):
            if path.stat().st_size >= ALLOW_LOG_MAX_BYTES:
                from coordinator_core.locked_write import LockTimeout, held_lock

                try:
                    with held_lock(path, lock_dir=path.parent, timeout=0.05, holder_label="host-guard-allows"):
                        if path.stat().st_size >= ALLOW_LOG_MAX_BYTES:
                            path.replace(path.with_suffix(".jsonl.1"))
                except LockTimeout:
                    pass
        _append_record(path, rec)
    except Exception:
        pass


def _names_evaluated_guard(evaluation) -> bool:
    """True when the shim's evaluation (route warm|cold) names a guard in EVALUATED_ALLOW_GUARDS: that allow is a
    real evaluated verdict, the state the allow-log row already records."""
    return (isinstance(evaluation, dict) and evaluation.get("route") in ("warm", "cold")
            and isinstance(evaluation.get("guards_evaluated"), list)
            and any(g in EVALUATED_ALLOW_GUARDS for g in evaluation["guards_evaluated"]))


_SHELL_TOOLS = frozenset({"bash", "powershell", "shell", "exec_command", "run_command", "run_shell_command",
                          "run_terminal_command", "run_terminal_cmd"})
_MAX_TEXT = 65536
_NESTED_RE = re.compile(r"\b(?:(?:ba|z|da|k)?sh|pwsh|powershell)(?:\.exe)?(?:[ \t]+[\w-]+){0,8}?"
                        r"[ \t]+-\w*c(?:ommand)?[ \t]+(['\"])(.*?)\1", re.I | re.S)
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)
_PREFIX_RE = re.compile(r"(?:sudo|env|command|exec|time|timeout|nohup|nice|xargs|then|do|else|cmd(?:\.exe)?|/c|[{!]"
                        r"|\d+[a-z]?|-\S*|\w+=\S*)$", re.I)
_GIT_OPTIONS_RE = re.compile(r"(?:(?:-[cC] +\S+|-\S+) +)*")
_GIT_RE = re.compile(
    r"push .*?(?<= )(?:--force|--mirror|--delete|-[a-zA-Z]{0,8}[fd][a-zA-Z]{0,8}(?= |$)|\+\S|:\S)|stash (?:drop|clear)"
    r"|branch (?:.*?(?<= )-[a-zA-Z]*D|(?=.*--delete).*--force)|(?:checkout|switch) .*?(?<= )(?:-[a-zA-Z]*f(?= |$)|--force)|filter-branch")
_WORK_LOSS_RE = re.compile(
    r"reset .*?(?<= )--ha(?:r|rd)?(?= |$)|clean (?!.*(?<= )(?:-[a-zA-Z]*n|--dry-run)).*?(?<= )(?:-[a-zA-Z]*f|--force)")
_PUBLISH_RE = re.compile(r"p4 .*?(?<= )(?:submit|shelve)\b|gh (?:pr merge|release create)\b", re.I)
_ENGINE_DOWN = frozenset({"no_engine_root", "import_error", "run_error", "engine-unreachable", "exception"})
_REPLACEABLE = frozenset({"node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".pytest_cache",
                          "scratch", "tmp", "temp", "$tmpdir"})


def _without_heredocs(text):
    """`text` without the here-documents that no shell runs."""
    lines = text.split("\n")
    ends, kept, end = {line.strip() for line in lines}, [], None
    for line in lines:
        if end is None:
            kept.append(line)
            opened = re.search(r"<<-?\s*['\"]?([A-Za-z_]\w*)", line)
            if opened and opened[1] in ends and not re.search(r"(?:^|[\s/|;&])(?:ba|z|da|k)?sh(?=\s|$)", line):
                end = opened[1]
        elif line.strip() == end:
            end = None
    return "\n".join(kept)


def _irreversible_text(command, engine_down=False):
    """What `command` would do for good, read from its text alone; None when no such shape is seen. Quoted text is
    one word, except the script handed to another shell. A recursive delete of build output or temp files passes, and so does
    a hard reset or forced clean with `engine_down`."""
    text = _without_heredocs(command[:_MAX_TEXT].replace("\\\n", " "))
    text = _QUOTED_RE.sub(lambda m: re.sub(r"[\s;&|`()]", "_", m[0][1:-1]), _NESTED_RE.sub(r";\2;", text))
    for segment in re.split(r"[;&|\n`()]+", text):
        words = segment.split()
        at = next((i for i, word in enumerate(words) if not _PREFIX_RE.match(word)), len(words))
        words = words[at:]
        verb = re.split(r"[/\\]", words[0])[-1].lower().removesuffix(".exe") if words else ""
        flags = [w.lower() for w in words[1:] if w[0] == "-"]
        if verb == "git":
            rest = " ".join(words[1:])
            at = _GIT_OPTIONS_RE.match(rest).end()
            found = _GIT_RE.match(rest, at) or (None if engine_down else _WORK_LOSS_RE.match(rest, at))
            if found:
                return "`git %s`" % found.group(0)[:80]
            continue
        if verb in ("p4", "gh"):
            found = _PUBLISH_RE.match(" ".join([verb, *words[1:]]))
            if found:
                return "`%s`" % found.group(0)[:80]
            continue
        if verb == "rm":
            recursive = any(f == "--recursive" or (f[1:2] != "-" and "r" in f) for f in flags)
        elif verb in ("remove-item", "ri", "rd", "rmdir", "del", "erase"):
            recursive = any(len(f) > 1 and "-recurse".startswith(f) for f in flags) or "/s" in segment.lower().split()
        else:
            continue
        if recursive:
            targets = [w for w in words[1:] if w[0] != "-" and w.lower() not in ("/s", "/q", "/f")]
            for target in targets or ["what is piped to it"]:
                parts = re.split(r"[/\\]", target.lower())
                if ".." in parts or _REPLACEABLE.isdisjoint(parts):
                    return "a recursive delete of %s" % target[:80]
    return None


def _refused(host, cause, why):
    reason = ("Klabauter guard could not run (%s), and this command cannot be undone, so it was refused: %s Try again; "
              "if it is refused again, the guard needs repair: tell the user." % (cause, why))
    if host in ("agy", "mistral"):
        return {"decision": "deny", "reason": reason}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def refuse_unjudged(host, stdin_text, cause):
    """The refusal for an irreversible shell command by the text check alone, else None."""
    payload = _parse_single_object(stdin_text or "")
    if not isinstance(payload, dict):
        return None
    call = payload.get("toolCall")
    name, args = (call.get("name"), call.get("args")) if isinstance(call, dict) else (payload.get("tool_name"), payload.get("tool_input"))
    if str(name).rpartition(".")[2].lower() not in _SHELL_TOOLS or not isinstance(args, dict):
        return None
    command = next((args[key] for key in ("command", "cmd", "CommandLine") if isinstance(args.get(key), str)), "")
    found = _irreversible_text(command, cause in _ENGINE_DOWN)
    return _refused(host, cause, "%s." % found) if found else None


def _classify_irreversible(host, stdin_text, engine_root, *, failure=None, push_status=None):
    """One bounded attempt: (deny reason, why unchecked, notice owed, closed list read). Keep the closed-list result
    even if the backstop cannot finish."""
    box = {}

    def work():
        try:
            payload = _parse_single_object(stdin_text or "")
            if not isinstance(payload, dict):
                box["unchecked"] = "no_payload"
                return
            if engine_root and Path(engine_root).is_dir():
                _place_engine_root(engine_root)
            from coordinator_core.host_hooks.contract import adapter_for

            adapter = adapter_for(host)
            event = adapter.adapt_event(payload)
            if event.event != "PreToolUse":
                return
            shell = event.tool_name in ("Bash", "PowerShell")
            if not shell and host != "agy":
                box["unchecked"] = "no_shell_call"  # the text check knows the shell tools of every host
                return
            env = None
            if shell:
                command = event.tool_input.get("command")
                if not isinstance(command, str) or not command.strip():
                    box["unchecked"] = "no_command"
                    return
                from coordinator_core.host_hooks.host_commands import forms, host_refusal

                question = adapter.engine_event(event)
                env = (question or {}).get("env")
                # A push can be cleared only by four completed checks on this request.
                matched = forms(command, event.tool_name == "PowerShell")
                box["deny"] = host_refusal(matched, env, push_judged=True)
                box["listed"] = True
                if box["deny"]:
                    return
                if push_status is not True:
                    box["push"] = host_refusal(matched, env, push_judged=False)
                try:
                    from coordinator_core import protected_rm_target
                    from coordinator_core.hooks import _unjudged_work_loss

                    box["deny"] = protected_rm_target.native_refusal(question)
                    if box["deny"]:
                        return
                    if failure in ("late", "worker-lost"):
                        box["deny"] = _unjudged_work_loss.refusal(question)
                        if box["deny"]:
                            return
                    else:
                        box["notice"] = _unjudged_work_loss.destroys_work(question)
                except Exception:
                    box["unchecked"] = "classifier_unavailable"

            backstop = _load_backstop(engine_root)
            if host == "agy" and failure != "partial":
                verdict = backstop.degrade_match(event, env=env)
            else:
                verdict = backstop.match(event)
            if verdict:
                box["deny"] = verdict.get("reason") or "irreversible command"
            elif box.get("push") and push_status is None:
                box["checked"] = backstop.push_judged(backstop.take_trace())
        except Exception:
            box["unchecked"] = "classifier_unavailable"

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(CLASSIFY_WALL_SECS)
    timed_out, listed = worker.is_alive(), box.get("listed", False)
    unchecked = "classifier_timeout" if timed_out else box.get("unchecked")
    push = box.get("push") if timed_out or not box.get("checked") else None
    return box.get("deny") or push, unchecked, box.get("notice", False), listed


def _degrade(host, cause, budget_secs, cpu_secs=None, stdin_text=None, engine_root=None, detail=None,
             *, failure=None, push_status=None):
    """Keep the host’s advisory shape. Codex must never receive an explicit permission grant."""
    # The MCP caller can enter here before guard() has placed the engine on sys.path.
    if not (detail or {}).get("engine_root_error") and (not engine_root or not Path(engine_root).is_dir()):
        engine_root, error = _resolve_engine_root(engine_root)
        if error:
            detail = {**(detail or {}), "engine_root_error": error}
    deny, unchecked, notice, listed = _classify_irreversible(
        host, stdin_text, engine_root, failure=failure, push_status=push_status)
    text_only = unchecked and not listed
    refused = refuse_unjudged(host, stdin_text, cause) if text_only and not deny else None
    if refused:
        _record_degrade(host, cause, budget_secs, cpu_secs, verdict="deny", unchecked=unchecked, detail=detail)
        return refused, "degraded"
    if host != "agy" and not (deny or notice):
        _record_degrade(host, cause, budget_secs, cpu_secs, detail=detail)
        return _neutral(host), "degraded"
    _record_degrade(host, cause, budget_secs, cpu_secs, verdict="deny" if deny else "allow",
                    unchecked=unchecked, detail=detail)
    if deny:
        text = "Klabauter guard unavailable (%s). %s" % (cause, deny)
    else:
        note = ("only a text check for irreversible commands ran (%s)" % unchecked) if text_only else \
            ("irreversible-class check also unavailable (%s)" % unchecked) if unchecked else \
            "no irreversible-class match; every other guard is off"
        text = "WARNING: Klabauter guard DEGRADED (%s); %s; proceeding open" % (cause, note)
    if host in ("agy", "mistral"):
        return {"decision": "deny" if deny else "allow",
                "system_message" if host == "mistral" and not deny else "reason": text}, "degraded"
    body = {"hookEventName": "PreToolUse"}
    if deny:
        body.update(permissionDecision="deny", permissionDecisionReason=text)
    else:
        # trap: no decision goes along, since an explicit allow skips Muse's own approval.
        body["additionalContext"] = text
    return {"hookSpecificOutput": body}, "degraded"


def _run_shim(host: str, stdin_text: str, engine_root: str | None, box: dict[str, Any]) -> None:
    """Worker body. Stamps box["phase"] (thread_start, import, run, done) and box["marks"] (perf_counter at
    thread start, import done, run done) and binds box["steps"] as the shim's step record, so a timeout row can
    name where the wall went."""
    marks = box.setdefault("marks", {})
    marks["thread_started"] = time.perf_counter()
    box["phase"] = "import"
    try:
        shim = _load_shim(engine_root)
    except Exception as exc:
        box["cause"] = "import_error"
        box["detail"] = _exc_detail(exc)
        return
    marks["imported"] = time.perf_counter()
    box["phase"] = "run"
    try:
        from coordinator_core.host_hooks import step_trace
    except Exception:  # an older engine has no step record
        pass
    else:
        box["steps"] = {"request": box.setdefault("request", object())}
        step_trace.bind(box["steps"])
        box["step_trace"] = step_trace
    try:
        take_eval = getattr(shim, "take_evaluation", None)
        if take_eval:
            take_eval()
        box["answer"] = shim.run(host, stdin_text)
        box["evaluation"] = take_eval() if take_eval else None
        marks["ran"] = time.perf_counter()
        box["phase"] = "done"
    except BaseException as exc:  # SystemExit on this worker must keep the entry mark
        box["cause"] = "run_error"
        box["detail"] = _exc_detail(exc)


def _timeout_detail(box: dict[str, Any], t0: float, now: float) -> dict:
    """Timeout-row detail: `phase` the worker was in at expiry (thread_start when it never ran) and the ms spent
    reaching each mark, measured from `t0` (worker.start); a phase still open is measured up to `now`. With a
    step record, also `running`, `running_ms` and `steps`."""
    phase = box.get("phase") or "thread_start"
    marks = dict(box.get("marks") or {})
    ms = lambda a, b: round((b - a) * 1000, 1)
    started = marks.get("thread_started")
    imported = marks.get("imported")
    detail = {"phase": phase, "thread_start_ms": ms(t0, started if started is not None else now)}
    if started is not None:
        detail["import_ms"] = ms(started, imported if imported is not None else now)
    if imported is not None:
        detail["run_ms"] = ms(imported, marks.get("ran", now))
    trace = box.get("step_trace")
    if trace is not None:
        detail.update(trace.snapshot(box["steps"], now))
    return detail


def _unanswered(box, deadline=None):
    """A socket miss says nothing about whether a guard saw this command."""
    steps = box.get("steps") or {}
    request = box["request"]
    token, state = steps.get("unanswered", (None, None))
    active, started = steps.get("judging", (None, None))
    if deadline is not None and active is request and started <= deadline:
        state = "late"
    elif token is not request:
        state = None
    owner, passed, stamp = steps.get("push", (None, False, 0.0))
    if owner is not request:
        return state, None
    return state, passed and (deadline is None or stamp <= deadline)


def guard(host, stdin_text, engine_root, budget_secs=DEFAULT_BUDGET_SECS, pending=None) -> tuple:
    # trap: a Codex hook server started before 2026-12-24 passes `pending` and reloads this file; refusing it unguards that session.
    """Return (answer, state): "engine" for a Codex nested deny or a valid agy answer; "evaluated-allow" for a Codex
    {} or advisory whose evaluation names an EVALUATED_ALLOW_GUARDS guard; "neutral-unknown" for any other Codex bare {}
    (the shim emits it for a real neutral verdict, a warm miss and a caught internal error alike);
    else "degraded" with the host fallback verdict. Only "engine" may count as governance evidence."""
    named, host = host, _answering_host(host, stdin_text)

    box = {"request": object()}

    def degrade(cause, cpu_secs=None, detail=None, deadline=None):
        state, push_status = _unanswered(box, deadline)
        return _degrade(host, cause, budget_secs, cpu_secs, stdin_text, engine_root, detail,
                        failure=state, push_status=push_status)

    if not engine_root or not Path(engine_root).is_dir():
        engine_root, root_error = _resolve_engine_root(engine_root)
        if not engine_root or not Path(engine_root).is_dir():
            return degrade("no_engine_root", detail={"engine_root_error": root_error} if root_error else None)
    if not isinstance(_parse_single_object(stdin_text or ""), dict):
        return degrade("bad_stdin")
    if named not in NEUTRAL and named not in HOST_ALIASES:
        return degrade("unknown_host", detail={"named_host": named})
    cpu0 = time.process_time()
    worker = threading.Thread(target=_run_shim, args=(host, stdin_text, engine_root, box), daemon=True)
    try:
        t0 = time.perf_counter()
        worker.start()
        worker.join(budget_secs)
        cpu_secs = round(time.process_time() - cpu0, 4)
        if worker.is_alive():
            return degrade("timeout", cpu_secs, _timeout_detail(box, t0, time.perf_counter()), t0 + budget_secs)
        if "cause" in box:
            return degrade(box["cause"], cpu_secs, box.get("detail"))
        answer = box.get("answer")
        if not _valid_answer(host, answer):
            return degrade("invalid_answer", cpu_secs)
        if _unanswered(box)[0] and "deny" not in (answer.get("decision"),
                                                  answer.get("hookSpecificOutput", {}).get("permissionDecision")):
            return degrade("unanswered", cpu_secs)
        if host == "codex":
            _record_allow(host, box.get("evaluation"), answer)
        if host == "codex" and (answer == {} or _is_codex_advisory(answer)):
            return answer, EVALUATED_ALLOW if _names_evaluated_guard(box.get("evaluation")) else NEUTRAL_UNKNOWN
        if host in ("grok", "muse") and answer.get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
            return answer, NEUTRAL_UNKNOWN
        if host == "mistral" and answer.get("decision") != "deny":
            return answer, NEUTRAL_UNKNOWN
        # Trap: a non-deny agy answer is never forwarded as an ask (agy -p auto-approves it); it becomes an
        # allow that keeps the advisory reason and never counts as governance.
        if host == "agy" and answer["decision"] != "deny":
            reason = answer.get("reason")
            if isinstance(reason, str) and reason:
                return {"decision": "allow", "reason": reason}, NEUTRAL_UNKNOWN
            return _neutral(host), NEUTRAL_UNKNOWN
        return answer, "engine"
    except Exception as exc:
        return degrade("run_error", None, _exc_detail(exc))


def _argv_value(argv, flag):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def main(argv=None) -> int:
    """Print one JSON line on stdout and the state on stderr; exit 0 whatever happens.

    A handled degrade answers the host's neutral object. Only an exception escaping _answer's own
    handlers (BaseException included) answers the typed advisory `{"systemMessage": "<hook>: degraded: ..."}`."""
    sent = []
    try:
        return _answer(argv, sent)
    except BaseException as exc:  # a hook must never break the session
        if not sent:
            try:
                sys.stdout.write(json.dumps({"systemMessage": f"{HOOK}: degraded: {type(exc).__name__}: {exc}"}) + "\n")
                sys.stdout.flush()
                sys.stderr.write("degraded\n")
            except BaseException:
                pass
        return 0


def _answer(argv, sent) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host = _argv_value(argv, "--host") or ""
    answer, state = _neutral(host), "degraded"
    stdin_text, engine_root = "", _argv_value(argv, "--engine-root")
    try:
        try:
            stdin_text = sys.stdin.read()
        except Exception:
            stdin_text = ""
        # Trap: the in-process shim and engine print notices on stderr; the contract is `state` alone.
        with contextlib.redirect_stderr(io.StringIO()):
            answer, state = guard(host, stdin_text, engine_root)
    except Exception:
        try:
            answer, state = _degrade(_answering_host(host, stdin_text), "run_error", DEFAULT_BUDGET_SECS, None,
                                     stdin_text, engine_root)
        except Exception:
            answer, state = _neutral(host), "degraded"
    sent.append(True)
    sys.stdout.write(json.dumps(answer) + "\n")
    sys.stdout.flush()
    sys.stderr.write(state + "\n")
    return 0


if __name__ == "__main__":
    if any(_a in ("-h", "--help") for _a in sys.argv[1:]):
        print("usage: unimatrix-host-guard [-h]\nunimatrix host guard hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
