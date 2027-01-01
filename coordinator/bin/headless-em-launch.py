#!/usr/bin/env python3
"""Launch codex, agy, grok, claude, mistral or muse as a headless EM carrying a launcher-written fire grant.

Usage: headless-em-launch.py <codex|agy|grok|claude|mistral|muse> [--session-id ID] [--prepare-only] [--native-executable PATH]
       [--name NAME] [--resume ID] [--cwd DIR] [-- cli args...]
       headless-em-launch.py codex --cwd DIR --issued-submit HOST_PARAMS -- exec --json ...
       headless-em-launch.py --exit-check --session-id ID [--cwd DIR]
       headless-em-launch.py --resume-mint SUBMIT_REPLY --expected SHA256 [--receipt-sha256 SHA256] [--expected-session ID] --cwd DIR
       headless-em-launch.py claude --name NAME [--cwd DIR] -- "first prompt"
       (--help prints this text)

Without --native-executable the CLI is resolved from PATH (on Windows a .exe as-is, or codex's npm shim
mapped to its native exe). For Darwin codex exec --json, a profile installed by
scripts/build_darwin_diagnostic_codex.py selects its diagnostic binary. PTY commands receive no
diagnostic registration. An explicit --native-executable selects that executable.

Resolves the child session id (--session-id, else COORDINATOR_SESSION_ID, else a fresh uuid4; claude never
takes COORDINATOR_SESSION_ID, and a resume takes the resumed session's full id), writes
the grant for (session id, family), and hands the child COORDINATOR_SESSION_ID plus the grant token
(COORDINATOR_ALLOW_HEADLESS_EM_TOKEN). Exit 2 on a refusal, 127 when the CLI is not on PATH.

codex, agy and grok run as a supervised child (POSIX): when it exits 0 while a run its session fired is
neither landed nor halted, one stderr line per run names its fire_wait command and the launcher exits 3;
a non-zero child code is returned as is (a signal death as 128+signum). Codex exec --json also
propagates a failed engine_ask.submit or workflow.fire command reported by the native child. A check that itself fails exits 3.
--resume-mint uses the current registered host EM to fire a saved submit reply once, pinned by the
operator-supplied script digest. A host retaining the original reply can also pin its complete bytes,
including fire arguments, with --receipt-sha256. --expected-session compares the actual invoking
principal and its live workspace registration against a host-selected session ID. It prints the workflow.fire reply, including the fire ID for workflow.fire_wait.
--exit-check runs only that check (0 clean, 3 open runs or an unchecked exit): the Windows path, whose
--prepare-only JSON names its argv as "exit_check".

This is the only caller of write_headless_em_grant. It refuses when the calling env carries a worker
marker, so a worker cannot mint itself an EM grant; agent-worker-launch.py never writes one.
claude (both OSes) runs `claude --bg --resume <session id> [-n NAME] --settings FILE` captured in --cwd and
prints {"name", "id", "session_id"} JSON, id being the one claude printed; it is never exec'd. A new session is
first created under its id with `claude -p --session-id` (--prepare-only names that argv "seed_argv", to run first).
FILE is under <settings home>/state/headless-em-settings (mode 0600 on POSIX; on Windows it inherits the
directory's ACL) and its env carries the id, the provider and the grant token, because a `--bg` session takes its
env from the claude daemon. Resuming a session that has a `--bg` job passes no flags: claude keeps the job's saved
options, and a notice on stderr says when those do not give the session its id or token.
--prepare-only prints {argv, session_id, environment, exit_check[, seed_argv]} as JSON (the environment holds the token, and for
codex on Windows a shaped PATH: real pwsh dir first, Store alias dirs dropped) and execs nothing;
Windows non-prepare launches are refused because exec must not sit under python.exe.
The Muse startup card defaults to off. Use --muse-startup-card for one controlled,
supervised Muse launch. The card requires the native child's process generation.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
_REPO_ROOT = HERE.parents[1]

REFUSED = 2
EXIT_OPEN_RUNS = 3
SESSION_ENV = "COORDINATOR_SESSION_ID"
PROVIDER_ENV = "COORDINATOR_AGENT_PROVIDER"
_MUSE_CARD_SESSION_ENV = "COORDINATOR_MUSE_STARTUP_CARD_SESSION"
FAMILIES = ("codex", "agy", "grok", "claude", "mistral", "muse")
BG_TIMEOUT_S = 60
SEED_TIMEOUT_S = 150
SEED_PROMPT = "This session is being started. Reply with the single word ok and use no tools."
#: Session variables the spawned claude must not inherit from the caller.
_CLAUDE_INHERITED = ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                     "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN")
_BG_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_BG_ID = re.compile(r"\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{6,12})\b")


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def _worker_marker(environ) -> str:
    """Why this env is a worker's, or '' when it is not."""
    if str(environ.get("COORDINATOR_AGENT_WORKER", "")).lower() in ("1", "true", "yes"):
        return "COORDINATOR_AGENT_WORKER is set"
    role = environ.get("COORDINATOR_AGENT_ROLE")
    if role and role != "em":
        return f"COORDINATOR_AGENT_ROLE={role}"
    return ""


def _printed_id(text):
    """The session id `claude --bg` prints: a uuid, else a short hex id; '' when none is present."""
    found = _BG_UUID.findall(text or "") or _BG_ID.findall(text or "")
    return found[-1] if found else ""


class _LaunchRefused(ValueError):
    """A claude launch whose session id cannot be settled."""


def _claude_home(environ) -> Path:
    override = environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


def _json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry_live(entry: dict) -> bool:
    """Whether a registry entry's process is still running; a reused pid with another procStart is not."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from _unimatrix.proc import entry_live

    return entry_live(entry)


def _claude_sessions(environ) -> list:
    """(sessionId, name, job id, registry entry) rows from Claude's jobs, sessions and transcript state."""
    home = _claude_home(environ)
    rows = []
    for path in home.glob("jobs/*/state.json"):
        data = _json_dict(path)
        rows.append((data.get("sessionId"), data.get("name"), path.parent.name, None))
    for path in home.glob("sessions/*.json"):
        data = _json_dict(path)
        entry = None if data.get("unimatrixMirror") else data
        rows.append((data.get("sessionId"), data.get("name"), data.get("jobId"), entry))
    rows += [(path.stem, None, None, None) for path in home.glob("projects/*/*.jsonl")]
    return [row for row in rows if isinstance(row[0], str) and _BG_UUID.fullmatch(row[0])]


def _resumed_session_id(value: str, environ) -> str:
    """The full id of the one session `value` (full id, short id, job id or name) names; refuses a live one."""
    rows = _claude_sessions(environ)
    found = {row[0] for row in rows if row[0] == value}
    if not found:
        found = {sid for sid, name, job, _ in rows
                 if value in (name, job) or (re.fullmatch(r"[0-9a-f]{6,}", value) and sid.startswith(value))}
    if len(found) != 1:
        problem = "no session" if not found else f"{len(found)} sessions"
        raise _LaunchRefused(f"--resume {value!r} matches {problem}; pass the full session id")
    sid = found.pop()
    for row_sid, _, _, entry in rows:
        if row_sid == sid and entry and _entry_live(entry):
            raise _LaunchRefused(f"session {sid} is already running (claude would start a copy); stop it first")
    return sid


def _saved_job(sid: str, environ) -> Optional[tuple]:
    """(job id, name, saved flags) of the `--bg` job holding session `sid`, else None."""
    paths = sorted(_claude_home(environ).glob("jobs/*/state.json"), key=lambda p: not sid.startswith(p.parent.name))
    for path in paths:
        data = _json_dict(path)
        if sid in (data.get("sessionId"), data.get("resumeSessionId")):
            return path.parent.name, data.get("name"), list(data.get("respawnFlags") or [])
    return None


def _saved_env(flags) -> dict:
    """The env a job's saved `--settings` sets, or {}."""
    for i, flag in enumerate(flags):
        key, joined, value = str(flag).partition("=")
        if key != "--settings":
            continue
        try:
            given = str(value if joined else flags[i + 1])
            text = given if given.lstrip().startswith("{") else Path(given).read_text(encoding="utf-8")
            return dict(json.loads(text)["env"])
        except (IndexError, KeyError, TypeError, ValueError, OSError):
            return {}
    return {}


def _with_settings_file(argv, sid: str, env: dict, environ) -> list:
    """`argv` with its inline `--settings` JSON, plus `env`, moved into a file (0600 on POSIX) named by path.

    trap: the `--bg` job saves the path and reads it again on respawn, so the file is never removed here.
    """
    at = argv.index("--settings") + 1
    settings = json.loads(argv[at])
    settings["env"].update(env)
    folder = Path(_settings_bin_dir(environ)).parent / "state" / "headless-em-settings"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(dir=folder, suffix=".tmp")  # mkstemp creates 0600
    path = folder / f"{sid}.json"
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(settings, fh)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)  # a failed write must not leave the token behind
    return [*argv[:at], str(path), *argv[at + 1:]]


def _claude_options(extra) -> tuple:
    """Split the id-bearing options out of `extra`: (rest, --session-id value, --resume value, --settings value)."""
    flags = {"--session-id": "session", "--resume": "resume", "-r": "resume", "--settings": "settings"}
    rest, found = [], {}
    args = iter(extra)
    for arg in args:
        flag, joined, value = arg.partition("=")
        if flag in ("--continue", "-c", "--fork-session", "--from-pr", "--teleport"):
            raise _LaunchRefused(f"{flag} leaves the session id unknown; pass --resume <full session id>")
        if flag not in flags:
            rest.append(arg)
            continue
        if not joined:
            value = next(args, "")
        if not value or (not joined and value.startswith("-")):
            raise _LaunchRefused(f"{flag} needs a value")
        if found.setdefault(flags[flag], value) != value:
            raise _LaunchRefused(f"{flag} was given twice with different values")
    return rest, found.get("session"), found.get("resume"), found.get("settings")


def _claude_plan(cli, extra, *, session_id, name, resume, environ, mint, cwd=None) -> tuple:
    """(session id, `--bg` argv, seed argv or None, saved env or None) for one claude launch.

    Raises _LaunchRefused. `claude --bg` picks its own id and ignores `--session-id`, so a new session is
    first created under the id by a one-turn print run, then backgrounded with `--resume`. A `--bg` session
    also takes its env from the claude daemon, not from this process, so what the session must carry goes
    through `--settings`.

    trap: a session that already has a `--bg` job keeps that job's saved options, and `--resume` with any
    flag starts a copy under a new id. Such a resume carries no flag; `saved env` is what the job's options
    set, and is None for every other launch.
    """
    from coordinator_core.claude_plugin_flags import registered_plugin_flags

    rest, extra_sid, extra_resume, settings = _claude_options(extra)
    if resume and extra_resume and resume != extra_resume:
        raise _LaunchRefused("--resume was given twice with different values")
    if session_id and extra_sid and session_id != extra_sid:
        raise _LaunchRefused("the two --session-id values differ; pass one")
    resume, explicit = resume or extra_resume, session_id or extra_sid
    if explicit and not _BG_UUID.fullmatch(explicit):
        raise _LaunchRefused(f"--session-id {explicit!r} is not a lowercase uuid; pass one")
    if resume:
        sid = _resumed_session_id(resume, environ)
        if explicit and explicit != sid:
            raise _LaunchRefused(f"--session-id {explicit} is not the resumed session {sid}; drop --session-id")
        job = _saved_job(sid, environ)
        if job:
            job_id, job_name, saved = job
            flags = [a for a in rest if a.startswith("-")]
            if settings:
                flags.append("--settings")
            if name and name != job_name:
                flags.append("--name")
            if flags:
                raise _LaunchRefused(f"session {sid} keeps its saved options and claude would start a copy "
                                     f"if given more; drop {', '.join(flags)} (or run `claude rm {job_id}`, "
                                     f"which keeps the conversation)")
            return sid, [cli, "--bg", "--resume", sid, *rest], None, _saved_env(saved)
    else:
        sid = explicit or str(mint())
        if any(row[0] == sid for row in _claude_sessions(environ)):
            raise _LaunchRefused(f"session {sid} already exists; pass --resume {sid}")
    merged = {}
    if settings:
        try:
            merged = json.loads(settings if settings.lstrip().startswith("{")
                                else Path(cwd or "", settings).read_text(encoding="utf-8"))  # as claude would
            merged = {**merged, "env": dict(merged.get("env") or {})}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise _LaunchRefused(f"--settings cannot be read as a JSON object: {exc}") from exc
    merged.setdefault("env", {}).update({SESSION_ENV: sid, PROVIDER_ENV: "claude"})
    bg = [cli, "--bg", "--resume", sid, *(["-n", name] if name else []),
          "--settings", json.dumps(merged), *registered_plugin_flags(rest), *rest]
    if resume:
        return sid, bg, None, None
    model = next((rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "--model"), None)
    model = model or next((a.partition("=")[2] for a in rest if a.startswith("--model=")), None)
    seed = [cli, "-p", "--session-id", sid, *(["--model", model] if model else []), SEED_PROMPT]
    return sid, bg, seed, None


def _run_bg(argv, *, cwd, env, runner, name, seed=None) -> int:
    """Seed a new session when asked, run `claude --bg` captured, print {name, id, session_id} and return 0.

    Returns a refusal code when either run fails or the started session is not `env`'s session id; a
    session started under another id is stopped first. No message carries the EM token.
    """
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV

    token = env.get(HEADLESS_EM_TOKEN_ENV)

    def refuse(message: str) -> int:
        # claude's own output can quote what the child was given, token included.
        print(f"headless-em-launch: {message.replace(token, '<token>') if token else message}", file=sys.stderr)
        return REFUSED

    kw = {"cwd": cwd, "env": env, "capture_output": True, "text": True, "timeout": BG_TIMEOUT_S,
          "encoding": "utf-8", "errors": "replace", "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    if seed:
        try:
            done = runner(seed, **{**kw, "timeout": SEED_TIMEOUT_S, "stdin": subprocess.DEVNULL})
        except (OSError, subprocess.TimeoutExpired) as exc:
            return refuse(f"creating the claude session failed: {exc}")
        if done.returncode != 0:
            return refuse(f"creating the claude session exited {done.returncode}: "
                          f"{(done.stderr or done.stdout or '').strip()}")
    try:
        done = runner(argv, **kw)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return refuse(f"claude --bg failed: {exc}")
    if done.returncode != 0:
        return refuse(f"claude --bg exited {done.returncode}: {(done.stderr or '').strip()}")
    bg_id = _printed_id(done.stdout)
    if not bg_id:
        return refuse(f"claude --bg printed no session id: {(done.stdout or '').strip()!r}")
    sid = env[SESSION_ENV]
    started = _json_dict(_claude_home(env) / "jobs" / bg_id / "state.json").get("sessionId")
    said = f"{done.stdout or ''}\n{done.stderr or ''}"
    if name:  # whole token only: a short name must not eat letters out of "copy"
        said = re.sub(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", "", said)
    if (started and started != sid) or re.search(r"\bcopy\b", said) or (
            seed and not started and not sid.startswith(bg_id)):
        outcome = f"stop it with: claude stop {bg_id}"
        if not sid.startswith(bg_id) or (started and started != sid):
            try:
                if runner([argv[0], "stop", bg_id], **kw).returncode == 0:
                    outcome = "it was stopped"
            except (OSError, subprocess.TimeoutExpired):
                pass
        print(f"headless-em-launch: claude --bg started {bg_id} as a copy or under another id, not session {sid}; "
              f"{outcome}",
              file=sys.stderr)
        return REFUSED
    print(json.dumps({"name": name, "id": bg_id, "session_id": sid}))
    return 0


GROK_ENGINE_OPS = ("engine_ask.submit", "workflow.fire", "workflow.fire_status", "workflow.fire_wait",
                   "workflow.revise")

GROK_WORKER_EXES = ("sizing-assemble", "coordinator-doc-new")


def _installed_settings_home(environ) -> str:
    new, legacy = Path.home() / ".agent-coordinator-settings", Path.home() / ".coordinator-claude-settings"
    home = environ.get("COORDINATOR_SETTINGS_HOME")
    if not home or (
        new.exists()
        and os.path.normcase(os.path.normpath(home)) == os.path.normcase(os.path.normpath(str(legacy)))
    ):
        home = str(legacy if legacy.exists() and not new.exists() else new)
    return home


def _settings_bin_dir(environ) -> str:
    return str(Path(_installed_settings_home(environ)) / "bin")


_DAEMON_PID = re.compile(r"^\s*pid:\s*(\d+)", re.M)
_HOME_KEY = "COORDINATOR_SETTINGS_HOME"


def _proc_environ(pid: str, platform: str, runner) -> Optional[dict]:
    try:
        if platform.startswith("linux"):
            raw = Path(f"/proc/{pid}/environ").read_bytes()
            pairs = (e.decode("utf-8", "replace").partition("=") for e in raw.split(b"\0") if e)
            return {k: v for k, sep, v in pairs if sep}
        if platform == "darwin":
            done = runner(["ps", "eww", "-p", pid, "-o", "command="], capture_output=True, text=True, timeout=10,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if done.returncode != 0:
                return None
            match = re.search(rf"(?:^|\s){_HOME_KEY}=(.*?)(?=\s[A-Za-z_][A-Za-z0-9_]*=|$)", done.stdout or "")
            if match:
                return {_HOME_KEY: match.group(1)}
            # ps omits the environment it may not read; only a visible one proves the key unset
            return {} if re.search(r"(?:^|\s)(?:HOME|PATH)=", done.stdout or "") else None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _daemon_settings_home(runner, platform: str, cli: str = "claude",
                          read_environ=None) -> tuple[str, Optional[str], str]:
    try:
        done = runner([cli, "daemon", "status"], capture_output=True, text=True, timeout=15,
                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return "unreadable", None, f"claude daemon status failed: {exc}"
    match = _DAEMON_PID.search(done.stdout or "")
    if not match:
        return "none", None, ""
    pid = match.group(1)
    if platform.startswith("win"):
        return "unreadable", None, f"daemon pid {pid} environment is not readable on {platform}"
    env = (read_environ or (lambda p: _proc_environ(p, platform, runner)))(pid)
    if env is None:
        return "unreadable", None, f"daemon pid {pid} environment could not be read"
    theirs = env.get(_HOME_KEY) or None
    bin_dir = _settings_bin_dir({_HOME_KEY: theirs} if theirs else {})
    if "PATH" in env and bin_dir not in env["PATH"].split(os.pathsep):
        return "read", theirs, f"daemon pid {pid} has no {bin_dir} on PATH, so its sessions need coordinator-invoke by full path"
    return "read", theirs, ""


def _daemon_home_refusal(state: str, theirs, ours: str) -> Optional[str]:
    """The refusal when the daemon's sessions would resolve another settings home than `ours`; an unset one is the default."""
    if state != "read":
        return None
    used = _installed_settings_home({_HOME_KEY: theirs} if theirs else {})

    def norm(p: str) -> str:
        return os.path.normcase(os.path.realpath(p))

    if norm(used) == norm(ours):
        return None
    shown = theirs or f"unset (default {used})"
    return (f"headless-em-launch: claude daemon is running with COORDINATOR_SETTINGS_HOME={shown}, not {ours}; "
            f"relaunch with COORDINATOR_SETTINGS_HOME={used}, or once every background session of this user is done "
            "(claude daemon status lists them; the stop ends them all): claude daemon stop --any")


def _grok_launch_args(extra, environ, platform) -> list[str]:
    """`extra` led by `--permission-mode auto` and one `--allow Bash(<abs coordinator-invoke> <op>:*)` per engine op, plus one `Bash(<abs exe>:*)` per
    worker executable in `GROK_WORKER_EXES` (the settings-home bin only, never a blanket Execute).

    grok does not expand `$HOME` when matching, so each rule names the resolved absolute path. A caller's
    own `--permission-mode` and any allow rule it already passed are kept, never doubled.
    """
    exe = str(Path(_settings_bin_dir(environ)) / ("coordinator-invoke.exe" if platform == "win32"
                                                  else "coordinator-invoke"))
    head = [] if any(a == "--permission-mode" or a.startswith("--permission-mode=") for a in extra) \
        else ["--permission-mode", "auto"]
    suffix = ".exe" if platform == "win32" else ""
    rules = [f"Bash({exe} {op}:*)" for op in GROK_ENGINE_OPS]
    rules += [f"Bash({Path(_settings_bin_dir(environ)) / (name + suffix)}:*)" for name in GROK_WORKER_EXES]
    for rule in rules:
        if rule not in extra:
            head += ["--allow", rule]
    from coordinator_core.agent_pipe.model_tiers import GROK_EM_EFFORT, LAUNCH_TIERS, resolve

    if not any(a in ("--model", "-m") or a.startswith("--model=") for a in extra):
        head += ["--model", resolve("grok", LAUNCH_TIERS["em"])[1]]
    if not any(a in ("--reasoning-effort", "--effort") or a.startswith("--reasoning-effort=")
               or a.startswith("--effort=") for a in extra):
        head += ["--reasoning-effort", GROK_EM_EFFORT]
    return [*head, *extra]


# Fixed card. It does not name a task. The sealed prompt file is never the write target.
GROK_XS_CARD = (
    "Headless Grok EM. The EM token is already set; do not probe it. "
    "A confident XS edit is at most 3 files and 150 changed lines, tests included, then coordinator-safe-commit. "
    "Do not open the stop-rule file, the sizing skill, or the EM wiki, and do not leave the workspace, before that edit. "
    "A code change in this workspace is done in this session, including one larger than an XS edit. Do not start a workflow for it. "
    "Finish that code change in one pass. "
    "When that change is in the workspace, stop.\n\n"
)


def _write_grok_prompt(text: str) -> str:
    """Write `text` to a new temp file and return its path. The caller keeps the source file."""
    import cc_invoke  # noqa: PLC0415

    cc_invoke.ensure_engine_on_path(__file__)
    from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

    fd, name = tempfile.mkstemp(prefix="grok-em-prompt-", suffix=".txt", dir=managed_tempdir())
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return name


def _attach_grok_xs_card(extra) -> list[str]:
    """Put the XS card in front of a grok prompt and pass it as `--prompt-file`.

    `-p` and `--prompt-file` both land in a new temp file. The source file is only read.
    Args with no prompt pass through, so a non-prompt grok launch is unchanged.
    """
    extra = list(extra)
    out: list[str] = []
    index = 0
    while index < len(extra):
        arg = extra[index]
        if arg in ("-p", "--prompt") and index + 1 < len(extra):
            out += ["--prompt-file", _write_grok_prompt(GROK_XS_CARD + extra[index + 1])]
            index += 2
            continue
        if arg == "--prompt-file" and index + 1 < len(extra):
            body = Path(extra[index + 1]).read_text(encoding="utf-8")
            out += ["--prompt-file", _write_grok_prompt(GROK_XS_CARD + body)]
            index += 2
            continue
        if arg.startswith("--prompt-file="):
            body = Path(arg.split("=", 1)[1]).read_text(encoding="utf-8")
            out.append("--prompt-file")
            out.append(_write_grok_prompt(GROK_XS_CARD + body))
            index += 1
            continue
        out.append(arg)
        index += 1
    return out


def _engine_root_for_catalogue() -> Optional[Path]:
    """The engine root carrying `coordinator_core/agent_pipe/model_tiers.py`.

    trap: an installed launcher (e.g. under `<settings-home>/unimatrix/coordinator/bin/`)
    has a `parents[2]` that is NOT a repo root, so the source-layout walk finds no
    catalogue and the model/thinking flags were silently omitted. The klabauter
    resolver ladder (bin-local `_resolve_agent_klabauter.py`, same dir as this file)
    resolves the engine root from any install location; the source-layout walk stays
    as the fallback for a source-tree launch.
    """
    resolver_path = Path(__file__).resolve().parent / "_resolve_agent_klabauter.py"
    if resolver_path.is_file():
        import importlib.util

        spec = importlib.util.spec_from_file_location("_em_launch_resolve_klabauter", resolver_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
                root, _cls = mod.resolve_agent_klabauter_root_with_class()
                if root and (Path(root) / "coordinator_core" / "agent_pipe" / "model_tiers.py").is_file():
                    return Path(root)
            except Exception:
                pass
    root = Path(__file__).resolve().parents[2]
    if (root / "coordinator_core" / "agent_pipe" / "model_tiers.py").is_file():
        return root
    return None


def _ensure_catalogue_on_path() -> None:
    import sys as _sys

    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke

    if cc_invoke.ensure_engine_on_path(__file__):
        return
    catalogue_root = _engine_root_for_catalogue()
    if catalogue_root is not None and str(catalogue_root) not in _sys.path:
        _sys.path.insert(0, str(catalogue_root))


def _mistral_launch_args(extra: list[str], child_env: dict[str, str]) -> list[str]:
    """`--model <em model> --thinking <em effort>` unless the caller already set them.

    Mirrors coordinator/bin/vibe-coordinator.py `_plan_flags`: EM-role model and thinking
    level from `coordinator_core.agent_pipe.model_tiers` (PM ruling 2026-12-02: em effort
    is high); a copy of this file launched outside the repo keeps the CLI default rather
    than inventing an id. The model is the table pin (deterministic headless spawn); the
    interactive shim alone auto-upgrades through the vibe catalog. Mistral's headless
    binary is `vibe`. Apply the resolved EM tier's depth settings to its child environment.
    """

    _ensure_catalogue_on_path()
    try:
        from coordinator_core.agent_pipe.model_tiers import LAUNCH_TIERS, effort_for_role, resolve
    except Exception:
        return []
    from coordinator_core.agent_pipe.start_context import depth_reduction_env, profile_for, reduction_env

    tier, model = resolve("mistral", LAUNCH_TIERS["em"])
    profile = profile_for(None)
    child_env.update(reduction_env("mistral", profile))
    child_env.update(depth_reduction_env("mistral", profile, tier))
    flags: list[str] = []
    if not any(a in ("--model", "-m") or a.startswith("--model=") for a in extra):
        flags += ["--model", model]
    if not any(a == "--thinking" or a.startswith("--thinking=") for a in extra):
        flags += ["--thinking", effort_for_role("mistral", "em")]
    return flags


def _muse_launch_args(extra: list[str], environ, cwd=None, session_id=None) -> list[str]:
    """Full muse argv after the binary: `exec` first, then defaults, then the caller's rest; caller flags win.

    A leading `exec` in `extra` is consumed here, never re-appended after the defaults (muse rejects
    exec options placed before the subcommand). Headless defaults: the grant workspace and session id
    when known, `--trust-workspace`, and `--approval-mode never` (sandbox kept; no `--yolo`).
    """

    _ensure_catalogue_on_path()
    try:
        from coordinator_core.agent_pipe.model_tiers import LAUNCH_TIERS, MUSE_EM_EFFORT, compaction_flags, resolve
    except Exception:
        MUSE_EM_EFFORT = LAUNCH_TIERS = resolve = compaction_flags = None
    rest = list(extra[1:] if extra and extra[0] == "exec" else extra)
    flags: list[str] = ["exec"]
    if not any(a == "--contributor-mode" or a.startswith("--contributor-mode=") for a in rest):
        flags += ["--contributor-mode", "off"]
    if resolve is not None:
        caller_model = next((rest[i + 1] for i, a in enumerate(rest[:-1]) if a in ("--model", "-m")), None)
        caller_model = caller_model or next((a.split("=", 1)[1] for a in rest if a.startswith("--model=")), None)
        if caller_model is None:
            caller_model = resolve("muse", LAUNCH_TIERS["em"])[1]
            flags += ["--model", caller_model]
        if compaction_flags is not None and not any(
                a.startswith("--context-compaction-") for a in rest):
            flags += compaction_flags(caller_model)
        if not any(a == "--reasoning-effort" or a.startswith("--reasoning-effort=") for a in rest):
            flags += ["--reasoning-effort", MUSE_EM_EFFORT]
    if cwd and not any(a == "--workspace" or a.startswith("--workspace=") for a in rest):
        flags += ["--workspace", str(cwd)]
    if session_id and not any(a == "--session-id" or a.startswith("--session-id=") for a in rest):
        flags += ["--session-id", str(session_id)]
    if not any(a == "--trust-workspace" for a in rest):
        flags += ["--trust-workspace"]
    if not any(a == "--approval-mode" or a.startswith("--approval-mode=") or a in ("--disable-approval", "--yolo") for a in rest):
        flags += ["--approval-mode", "never"]
    if "--json" not in rest:
        flags += ["--json"]
    return [*flags, *rest]


def _grok_workdir_flag(extra: list[str], cwd: str | None) -> list[str]:
    """Supervised grok inherits this process cwd. The launch directory becomes grok's `--cwd`.

    A caller-supplied `--cwd` or `--cwd=PATH` is left as they wrote it.
    """
    if not cwd or "--cwd" in extra or any(str(item).startswith("--cwd=") for item in extra):
        return []
    return ["--cwd", cwd]


def _agy_launch_args(extra, cwd, environ=None) -> list[str]:
    """`extra` led by one `--add-dir` per workspace root, then `--dangerously-skip-permissions` once unless the caller passed `--mode`/`--sandbox`.

    Then the EM `--model` and `--effort` defaults, each only when the caller passed neither form of it.

    trap: `agy` sorts `--add-dir` paths alphabetically and sets `Command Working Directory` to `Active Workspaces[0]`,
    so `--add-dir ~/.coordinator` hijacks `Command Working Directory` away from `<cwd>`. When unsandboxed
    (`--dangerously-skip-permissions`), grant only `cwd or os.getcwd()`; grant `~/.coordinator`, `<machine lock root>`,
    and `agy_grant_guard.grant_dirs` (the settings home's `bin/` and `unimatrix/`, each only when it exists) only when
    sandboxed (`--mode`/`--sandbox`). Never the settings home or engine root whole.
    A caller's own `--mode`/`--sandbox` is kept and no bypass flag is stacked on it; any dir it already granted are kept, never doubled.

    Trap: agy has no read-only grant, so each add-dir is writable; `launch` hashes the granted dirs around
    the stage (`agy_grant_tamper`). When agy ships read-only grants, switch to them and drop the hash guard.
    """
    rest = [a for a in extra if a != "--dangerously-skip-permissions"]
    head = []
    granted = {rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "--add-dir"}
    sandboxed = any(a in ("--mode", "--sandbox") or a.startswith("--mode=") for a in rest)
    roots = [cwd or os.getcwd()]
    if sandboxed:
        from coordinator_core import agy_grant_guard
        from coordinator_core.locked_write import _machine_lock_dir

        roots += [
            str(Path.home() / ".coordinator"),
            str(_machine_lock_dir().parent),
            *map(str, agy_grant_guard.grant_dirs(environ)),
        ]
    for d in roots:
        if d not in granted:
            granted.add(d)
            head += ["--add-dir", d]
    if not sandboxed:
        head.append("--dangerously-skip-permissions")
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, LAUNCH_TIERS, resolve

    if not any(a in ("--model", "-m") or a.startswith("--model=") for a in rest):
        head += ["--model", resolve("agy", LAUNCH_TIERS["em"])[1]]
    if not any(a == "--effort" or a.startswith("--effort=") for a in rest):
        head += ["--effort", AGY_EM_EFFORT]
    if any(a in ("-p", "--print") or a.startswith("--print=") for a in rest) and "--disable-slash-commands" not in rest:
        head.append("--disable-slash-commands")
    return [*head, *rest]


def _with_settings_bin(environ) -> str:
    """The caller's PATH with `<settings home>/bin` appended once, so agy's sandbox resolves coordinator-invoke.

    Reads the injected `environ`, not `os.environ`, so it mirrors `_settings_home.settings_home()`'s
    COORDINATOR_SETTINGS_HOME / `~/.agent-coordinator-settings` precedence rather than calling it.
    """
    bin_dir = _settings_bin_dir(environ)
    path_key = next((k for k in environ if k.upper() == "PATH"), None)
    entries = [e for e in (environ[path_key].split(os.pathsep) if path_key else []) if e]
    if bin_dir not in entries:
        entries.append(bin_dir)
    return os.pathsep.join(entries)


def _classified_submit_exit(command: str, code: int) -> int:
    """`code` when `command` is one unchained coordinator submit/fire or resume-mint, else 0."""
    try:
        argv = shlex.split(command)
        if len(argv) == 3 and Path(argv[0]).name in ("sh", "bash", "zsh", "dash", "ksh") and argv[1] in ("-c", "-lc"):
            command = argv[2]
            argv = shlex.split(command)
        if len(argv) < 2:
            return 0
        entry, operation = Path(argv[0]).name, argv[1]
        coordinator_fire = entry == "coordinator-invoke" and operation in ("engine_ask.submit", "workflow.fire")
        resume_mint = entry == "headless-em-launch" and operation == "--resume-mint"
        if not (coordinator_fire or resume_mint):
            return 0
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        if not any(token in (";", "&&", "||", "|", "&") for token in lexer):
            return code
    except ValueError:
        pass
    return 0


def _submit_exit(line: bytes) -> int:
    """Read a Codex tool completion's status, ignoring model text and unrelated failed commands."""
    try:
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            return 0
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            return 0
        code = item.get("exit_code")
        if type(code) is not int or code == 0 or not isinstance(item.get("command"), str):
            return 0
        return _classified_submit_exit(item["command"], code)
    except ValueError:
        return 0


def _muse_submit_exit(line: bytes) -> int:
    """Read a Muse tool result's status: its text is the bash tool's JSON (`command`, `exit_code`).

    Muse exits 0 when a submit inside the run fails, so this is the only failure signal on that route.
    """
    try:
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("payload_type") != "tool.result":
            return 0
        payload = event.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            return 0
        result = json.loads(payload["text"])
        if not isinstance(result, dict):
            return 0
        code = result.get("exit_code")
        if type(code) is not int or code == 0 or not isinstance(result.get("command"), str):
            return 0
        return _classified_submit_exit(result["command"], code)
    except ValueError:
        return 0


def _admit_launch(key) -> tuple:
    """`(admission, None)` when the agent-session launch is admitted, else `(admission, reason)`; a held launch prints the reason."""
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix import spawn_admission

    admission = spawn_admission.admit_before_spawn(key, 2.0)
    if admission.admitted:
        return admission, None
    print(f"headless-em-launch: not admitted: {admission.reason}", file=sys.stderr)
    return admission, admission.reason or "held"


def _release_launch(admission, child) -> None:
    """Free the reservation `_register_launch` took for `child`."""
    from _unimatrix import spawn_admission

    spawn_admission.release_spawn(admission, child)


def _register_launch(admission, child) -> None:
    """Reserve the admitted peak for `child` until it exits (a dead pid holds nothing)."""
    from _unimatrix import spawn_admission

    spawn_admission.register_spawn(admission, child)


def _no_console_kwargs(*, passthrough: bool = False) -> dict:
    """No-window spawn kwargs; works from a copy of this file that has no engine to import.

    `passthrough` keeps an uncaptured child's output reaching this process.
    """
    try:
        _ensure_catalogue_on_path()
        from coordinator_core.win_portability import no_console_creationflags, no_console_passthrough_kwargs
    except ImportError:
        kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if passthrough:
            kwargs.update(stdout=sys.stdout, stderr=sys.stderr)
        return kwargs
    return no_console_passthrough_kwargs() if passthrough else no_console_creationflags()


def _forward_piped(data: Optional[bytes], stream) -> None:
    """Write bytes a child piped, for a stream that had no descriptor to hand it."""
    if not data:
        return
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        stream.flush()
        buffer.write(data)
        buffer.flush()
    else:
        stream.write(data.decode("utf-8", "replace"))


def _run_admitted(admission, cmd, env, *, capture=False, cwd=None) -> subprocess.CompletedProcess:
    """`subprocess.run` that holds the admitted peak for the child's lifetime and frees it on exit."""
    from _unimatrix import spawn_admission

    run_kw = {"cwd": cwd} if cwd else {}
    if capture:
        run_kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(cmd, env=env, **run_kw, **_no_console_kwargs(passthrough=not capture)) as child:
        _register_launch(admission, child)
        try:
            out, err = child.communicate()
        except BaseException:
            child.kill()
            child.wait()
            raise
        finally:
            spawn_admission.release_spawn(admission, child)
    if not capture:
        _forward_piped(out, sys.stdout)
        _forward_piped(err, sys.stderr)
        out = err = None
    return subprocess.CompletedProcess(cmd, child.returncode, out, err)


def _spawn_muse_events(cmd, env) -> int:
    """Run muse streaming: forward its JSONL and retain the first failed submit or fire."""
    from coordinator_core.ops.workflow_fire.headless_em_grant import start_muse_granted_child

    admission, held = _admit_launch("headless-em-launch-muse")
    if held:
        return 1

    def start():
        return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, **_no_console_kwargs())

    with (start_muse_granted_child(env, start) if _MUSE_CARD_SESSION_ENV in env else start()) as child:
        _register_launch(admission, child)
        failure = 0
        try:
            for line in child.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                failure = failure or _muse_submit_exit(line)
            return child.wait() or failure
        finally:
            _release_launch(admission, child)


def _diagnostic_install(environ, *, host_submit=False):
    """Resolve one atomically installed native binary and its compiled endpoint."""
    package = "native-host-submit-v1" if host_submit else "native-diagnostics"
    generation = Path(_settings_bin_dir(environ)).parent / package / "current"
    if not generation.is_symlink():
        return None
    root = generation.parent
    info = root.lstat()
    generation = generation.resolve(strict=True)
    if (root.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077
            or generation.parent != root.resolve() or not generation.name.startswith("build-")):
        raise PermissionError("invalid host diagnostic installation")
    for member, expected_type in ((generation, stat.S_ISDIR), (generation / "codex", stat.S_ISREG),
                                  (generation / "socket-directory", stat.S_ISREG)):
        info = member.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022 or not expected_type(info.st_mode):
            raise PermissionError("unsafe native diagnostic installation member")
    if host_submit:
        client = (generation / "coordinator-invoke").lstat()
        if client.st_uid != os.getuid() or client.st_mode & 0o022 or not stat.S_ISREG(client.st_mode):
            raise PermissionError("unsafe installed submit client")
        host = generation / "codex-code-mode-host"
        info = host.lstat()
        if (info.st_uid != os.getuid() or info.st_mode & 0o022
                or not stat.S_ISREG(info.st_mode) or (os.name != "nt" and not os.access(host, os.X_OK))):
            raise PermissionError(f"unsafe or non-executable Code Mode host: {host}")
    directory = Path((generation / "socket-directory").read_text())
    if not directory.is_absolute():
        raise ValueError("diagnostic socket directory must be absolute")
    return generation / "codex", directory


def _spawn_codex_events(cmd, env, *, allocation=None, issued_deadline=None) -> int:
    """Forward the native JSON event stream immediately and retain the first failed submit or fire."""
    admission, held = _admit_launch("headless-em-launch-codex")
    if held:
        return 1
    install = _diagnostic_install(env, host_submit=True) if allocation else (
        _diagnostic_install(env) if sys.platform == "darwin" else None)
    if allocation:
        from coordinator_core.ops.workflow_fire.host_submit_door import serve_submit_connection
        from coordinator_core.warm.restricted_endpoint import diagnostic_spawn
        if not install or Path(cmd[0]).resolve() != install[0]:
            raise ValueError("issued native submit build unavailable")
        identity = dict(env)
        identity.pop("CODEX_THREAD_ID", None)
        def serve(conn, peer, parent):
            serve_submit_connection(conn, command_process=peer, native_process=parent,
                                    caller_env=identity.copy(), allocation=allocation)
        child_context = diagnostic_spawn(install[1], cmd, env, serve_submit=serve,
                                         before_spawn=issued_deadline.remaining_ns if issued_deadline else None)
    elif install and Path(cmd[0]).resolve() == install[0]:
        from coordinator_core.warm.restricted_endpoint import diagnostic_spawn
        child_context = diagnostic_spawn(install[1], cmd, env)
    else:
        child_context = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, **_no_console_kwargs())
    with child_context as child:
        _register_launch(admission, child)
        try:
            return _forward_codex_events(child, env, cmd, allocation, identity if allocation else None)
        finally:
            _release_launch(admission, child)


def _forward_codex_events(child, env, cmd, allocation, identity) -> int:
    """Forward `child`'s event stream to stdout; its exit code, else the first failed submit."""
    failure = 0
    observation = None
    for line in child.stdout:
        if observation is None and b'"thread.started"' in line:
            from coordinator_core.ops.workflow_fire.headless_em_grant import observe_codex_registration
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                event = None
            if isinstance(event, dict) and event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
                observation = observe_codex_registration(env, event["thread_id"], child.pid, _codex_workdir(cmd, os.getcwd()))
                if observation is not None and allocation:
                    identity["CODEX_THREAD_ID"] = event["thread_id"]
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        failure = failure or _submit_exit(line)
    code = child.wait()
    if observation is not None:
        observation.unlink(missing_ok=True)
    return code or failure


def _spawn(cmd, env, *, codex_events=False, cwd=None) -> int:
    """Run the CLI with inherited stdio and return its exit code (a signal death as 128+signum).

    SIGINT gets a no-op handler, not SIG_IGN: an ignored signal stays ignored across exec, a handler
    resets, so Ctrl-C reaches the CLI while the launcher survives to run the exit check.
    """
    prior = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        if codex_events:
            code = _spawn_codex_events(cmd, env)
        else:
            admission, held = _admit_launch("headless-em-launch-run")
            code = 1 if held else _run_admitted(admission, cmd, env, cwd=cwd).returncode
    finally:
        signal.signal(signal.SIGINT, prior)
    return 128 - code if code < 0 else code


def _spawn_captured(cmd, env, *, cwd=None) -> tuple:
    """Run the CLI with captured output: (exit code, stdout bytes, stderr bytes)."""
    admission, held = _admit_launch("headless-em-launch-captured")
    if held:
        return 1, b"", f"not admitted: {held}\n".encode("utf-8")
    done = _run_admitted(admission, cmd, env, capture=True, cwd=cwd)
    return done.returncode, done.stdout, done.stderr


def _run_agy_guarded(cmd, env, spawn_captured, *, cwd=None, spawn=_spawn):
    """Run an agy stage over hash-watched grant dirs; (code, refusal paths).

    The stage's output is held and released only when no granted file changed; a changed file discards
    it and returns the paths for the typed `agy_grant_tamper` refusal. When `watched` is empty (unsandboxed),
    stream stdio directly via `spawn` so stream-json events flush live.
    """
    from coordinator_core import agy_grant_guard

    dirs = [cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "--add-dir"]
    watched = [Path(d) for d in dirs if Path(d) in set(agy_grant_guard.grant_dirs(env))]
    if not watched and spawn_captured is _spawn_captured:
        if cwd and spawn is _spawn:
            return spawn(cmd, env, cwd=cwd), []
        return spawn(cmd, env), []
    before = agy_grant_guard.snapshot(watched)
    if cwd and spawn_captured is _spawn_captured:
        code, out, err = spawn_captured(cmd, env, cwd=cwd)
    else:
        code, out, err = spawn_captured(cmd, env)
    changed = agy_grant_guard.changed_paths(before, agy_grant_guard.snapshot(watched))
    if changed:
        agy_grant_guard.write_marker(changed)
        return code, changed
    sys.stdout.buffer.write(out)
    sys.stdout.flush()
    sys.stderr.buffer.write(err)
    sys.stderr.flush()
    return code, []


def _exit_check_failure_text(session_id, exc) -> str:
    """One-line `engine_failure.message` for an exit check that could not run; plain words when the helper is unimportable."""
    effect = f"The exit check failed for session {session_id}; the session is held open."
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from engine_failure import is_engine_failure, message

        if not is_engine_failure(exc):
            return f"headless-em-launch: exit check failed for session {session_id}: {exc}"
        return " ".join(message("headless-em-launch", exc, effect=effect).split())
    except ImportError:
        return f"headless-em-launch: exit check failed for session {session_id}; the coordinator engine is unavailable."


def exit_check(session_id, cwd=None, *, open_runs=None) -> int:
    """0 when every run this session fired is landed or halted, else EXIT_OPEN_RUNS.

    Prints one stderr line per open run. A check that cannot run is not a clean exit: it prints one
    line naming the failure and returns EXIT_OPEN_RUNS.
    """
    try:
        if open_runs is None:
            from coordinator_core.ops.workflow_fire.session_runs import open_runs_for_session as open_runs
        from coordinator_core.git.repo_root import show_toplevel
        start = cwd or os.getcwd()
        runs = open_runs(Path(show_toplevel(start) or start), session_id)
    except (RuntimeError, OSError, ImportError) as exc:
        print(_exit_check_failure_text(session_id, exc), file=sys.stderr)
        return EXIT_OPEN_RUNS
    for run in runs:
        print(f"headless-em-launch: run {run['run_id']} is {run['stage']}; wait: coordinator-invoke "
              f"workflow.fire_wait '{json.dumps({'fire_id': run['fire_id']})}'", file=sys.stderr)
    return EXIT_OPEN_RUNS if runs else 0


_CODEX_SUBCOMMANDS = ("exec", "e")


def _codex_writable_dirs(extra: list[str], cwd: str | None = None) -> list[str]:
    """`extra` with `--add-dir <machine lock root>` added: codex's workspace-write sandbox otherwise denies
    the engine's per-user lock sidecar, and engine_ask.submit refuses. With `cwd`, `-C <cwd>` too: the
    supervised spawn takes no cwd, so codex otherwise works in the caller's tree. Placed after an `exec`
    subcommand, whose own flags are the ones it reads."""
    from coordinator_core.locked_write import _machine_lock_dir

    root = str(_machine_lock_dir().parent)
    flag = [] if root in extra else ["--add-dir", root]
    if cwd and not {"-C", "--cd"} & set(extra):
        flag += ["-C", cwd]
    if not flag:
        return list(extra)
    if extra and extra[0] in _CODEX_SUBCOMMANDS:
        return [extra[0], *flag, *extra[1:]]
    return [*flag, *extra]


def _codex_workdir(extra: list[str], cwd: str | None) -> str:
    """The directory the codex child works in: the caller's `-C`/`--cd`, else `cwd`, else this process's."""
    for i, arg in enumerate(extra):
        if arg in ("-C", "--cd") and i + 1 < len(extra):
            return extra[i + 1]
        if arg.startswith("--cd="):
            return arg[len("--cd="):]
    return cwd or os.getcwd()


def launch(family, extra, *, session_id=None, which=shutil.which, spawn=_spawn, environ=None,
           prepare_only=False, platform=None, native_executable=None, mint=uuid.uuid4,
           name=None, resume=None, cwd=None, runner=subprocess.run, open_runs=None,
           spawn_captured=_spawn_captured, issued_submit=None, issued_deadline_fd=None,
           muse_startup_card=False) -> int:
    """Write the grant and run the CLI with the token env; returns an exit code.

    claude is not supervised: `claude --bg --resume <session id>` runs captured in `cwd` on both OSes, a new
    session being created under that id first (`_claude_plan`). Any other family runs under `spawn(cmd, env)`; its code is
    returned, except 0 becomes EXIT_OPEN_RUNS while a run the session fired is non-terminal.
    """
    from coordinator_core.ops.workflow_fire.headless_em_grant import (
        HEADLESS_EM_TOKEN_ENV, HeadlessEmGrantError, headless_em_grant_matches, muse_native_session_id, write_headless_em_grant)

    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    if family not in FAMILIES:
        print(f"headless-em-launch: refused: family must be one of {', '.join(FAMILIES)}", file=sys.stderr)
        return REFUSED
    marker = _worker_marker(environ)
    if marker:
        print(f"headless-em-launch: refused: a worker env cannot mint an EM grant ({marker})", file=sys.stderr)
        return REFUSED
    if muse_startup_card and (family != "muse" or prepare_only or spawn is not _spawn):
        print("headless-em-launch: --muse-startup-card requires a supervised Muse launch", file=sys.stderr)
        return REFUSED
    if (name or resume) and family != "claude":
        print("headless-em-launch: --name and --resume apply to claude only", file=sys.stderr)
        return REFUSED
    if platform == "win32" and not prepare_only and family != "claude":
        print("headless-em-launch: Windows launch must run in the current PowerShell process; "
              "use --prepare-only and start the CLI from it", file=sys.stderr)
        return REFUSED
    allocation = None
    bound = None
    if issued_deadline_fd is not None and issued_submit is None:
        print("headless-em-launch: refused: issued-deadline-requires-issued-submit", file=sys.stderr)
        return REFUSED
    if issued_submit is not None:
        if (family != "codex" or platform != "darwin" or prepare_only or native_executable
                or not cwd or extra[:1] != ["exec"] or "--json" not in extra):
            print("issued submit requires supervised Darwin codex exec --json and --cwd", file=sys.stderr)
            return REFUSED
        try:
            install = _diagnostic_install(environ, host_submit=True)
        except (OSError, ValueError) as exc:
            print(f"headless-em-launch: invalid issued-submit generation: {exc}; "
                  "rebuild it with build_darwin_diagnostic_codex.py --host-submit", file=sys.stderr)
            return REFUSED
        if not install:
            print("native-host-submit-v1 is not installed", file=sys.stderr)
            return REFUSED
        native_executable = str(install[0])
        from coordinator_core.ops.workflow_fire.issued_deadline import (
            DeadlineRefused, approval_from_fd, request_digest, snapshot_at,
        )
        if not os.path.samefile(_codex_workdir(extra, cwd), cwd):
            raise ValueError("issued submit workspace differs from the native launch workspace")
        issue = Path(issued_submit)
        info = issue.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                or issue.parent.resolve().is_relative_to(Path(cwd).resolve())):
            raise PermissionError("issued submit requires a private host allocation")
        authorized_params = json.loads(issue.read_bytes())
        try:
            approved = approval_from_fd(issued_deadline_fd) if issued_deadline_fd is not None else None
            directory_fd = os.open(issue.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                bound = snapshot_at(directory_fd, approved=approved, request_sha256=request_digest(authorized_params))
            finally:
                os.close(directory_fd)
        except DeadlineRefused as exc:
            print(f"headless-em-launch: refused: {exc}", file=sys.stderr)
            return REFUSED
    cli = native_executable
    if not cli and family == "codex" and platform == "darwin" and extra[:1] == ["exec"] and "--json" in extra:
        install = _diagnostic_install(environ)
        if install:
            cli = str(install[0])
    if not cli and family == "claude":
        cli = (which("claude.exe") if platform == "win32" else None) or which("claude")
    elif not cli and family == "mistral":
        # Mistral's CLI is `vibe` (host_registry), so the family-name search in
        # resolve_native_cli would look for a `mistral` binary; resolve `vibe` here instead.
        # A COORDINATOR_MISTRAL_CLI pin keeps the same override contract as the other families.
        pinned = environ.get("COORDINATOR_MISTRAL_CLI")
        cli = pinned if pinned and os.path.isfile(pinned) else (
            (which("vibe.exe") if platform == "win32" else None) or which("vibe"))
    elif not cli:
        from coordinator_core.codex_runner.resolve import CodexUnavailable, resolve_native_cli
        try:
            cli = resolve_native_cli(family, platform, which=which)
        except CodexUnavailable as exc:
            print(f"headless-em-launch: {exc}; pass --native-executable with its installed path", file=sys.stderr)
            return REFUSED
    if not cli:
        print(f"headless-em-launch: {family} is not on PATH", file=sys.stderr)
        return 127
    if platform == "win32" and not cli.lower().endswith(".exe"):
        print("headless-em-launch: Windows requires the native CLI .exe, not a .cmd/.bat shim; "
              "pass --native-executable with its installed path", file=sys.stderr)
        return REFUSED
    if family == "codex":
        from coordinator_core.codex_runner.sandbox_scratch import ScratchGrantRefused, ensure_sandbox_scratch
        try:
            ensure_sandbox_scratch(Path(_codex_workdir(extra, cwd)))
        except ScratchGrantRefused as exc:
            print(f"headless-em-launch: refused: {exc}", file=sys.stderr)
            return REFUSED
    seed = saved_env = token = None
    if family == "claude":
        try:
            sid, claude_cmd, seed, saved_env = _claude_plan(
                cli, extra, session_id=(session_id or "").strip(), name=name, resume=resume,
                environ=environ, mint=mint, cwd=cwd)
        except _LaunchRefused as exc:
            print(f"headless-em-launch: refused: {exc}", file=sys.stderr)
            return REFUSED
    else:
        sid = (session_id or environ.get(SESSION_ENV) or "").strip() or str(mint())
    if saved_env is not None:
        # A woken job cannot be handed a new token: keep the grant its saved one already matches.
        if saved_env.get(SESSION_ENV) == sid and headless_em_grant_matches(saved_env, sid, family):
            token = saved_env[HEADLESS_EM_TOKEN_ENV]
        else:
            missing = "a current EM token" if saved_env.get(SESSION_ENV) == sid else f"{SESSION_ENV}={sid}"
            print(f"headless-em-launch: notice: session {sid} wakes with its saved options, so its shell will "
                  f"not carry {missing}; `claude rm {_saved_job(sid, environ)[0]}` (the conversation is kept), "
                  "then resume, to set it",
                  file=sys.stderr)
    muse_args = _muse_launch_args(extra, environ, cwd=cwd, session_id=sid) if family == "muse" else []
    if token is None:
        try:
            if family == "muse" and muse_startup_card:
                token = write_headless_em_grant(sid, family, muse_session_id=muse_native_session_id(muse_args))
            else:
                token = write_headless_em_grant(sid, family)
        except HeadlessEmGrantError as exc:
            print(f"headless-em-launch: refused: {exc}", file=sys.stderr)
            return REFUSED
    if family == "claude" and saved_env is None:
        try:
            claude_cmd = _with_settings_file(claude_cmd, sid, {HEADLESS_EM_TOKEN_ENV: token}, environ)
        except OSError as exc:
            print(f"headless-em-launch: refused: the --settings file cannot be written: {exc}", file=sys.stderr)
            return REFUSED
    if issued_submit is not None:
        from coordinator_core.ops.workflow_fire.host_submit import HostSubmit
        allocation = HostSubmit(authorized_params=authorized_params, workspace=cwd,
                                receipt_directory=issue.parent, launcher_session_id=sid, issued_deadline=bound)
        config = {"COORDINATOR_HOST_SUBMIT_SOCKET": str(install[1] / "submit.sock"),
                  "PATH": str(install[0].parent) + os.pathsep + environ.get("PATH", os.defpath)}
        flags = []
        for key, value in config.items():
            flags.extend(["-c", f"shell_environment_policy.set.{key}={json.dumps(value)}"])
        extra = [extra[0], *flags, *extra[1:]]
    child = {SESSION_ENV: sid, HEADLESS_EM_TOKEN_ENV: token, PROVIDER_ENV: family}
    if family == "claude":
        child[_HOME_KEY] = _installed_settings_home(environ)
    if family == "codex":
        spec = importlib.util.spec_from_file_location(
            "unimatrix_codex_launch", HERE / "unimatrix-codex-launch.py")
        codex_launch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codex_launch)
        cmd = [cli, *codex_launch.em_effort_options(extra), *_codex_writable_dirs(extra, cwd)]
    elif family == "grok":
        try:
            prompted = _attach_grok_xs_card(extra)
        except OSError as exc:
            print(f"headless-em-launch: refused: grok prompt: {exc}", file=sys.stderr)
            return REFUSED
        cmd = [cli, *_grok_launch_args(prompted, environ, platform), *_grok_workdir_flag(extra, cwd)]
    elif family == "agy":
        cmd = [cli, *_agy_launch_args(extra, cwd, environ)]
    elif family == "claude":
        cmd = claude_cmd
    elif family == "mistral":
        cmd = [cli, *_mistral_launch_args(extra, child), *extra]
    elif family == "muse":
        cmd = [cli, *muse_args]
    else:
        cmd = [cli, *extra]
    if family == "codex":
        # A restricted child can read the physical engine but lack traversal of its launcher-side alias.
        for key in ("COORDINATOR_ENGINE_ROOT", "COORDINATOR_DOOR_ENGINE_ROOT"):
            root = environ.get(key)
            if root and os.path.isabs(root):
                try:
                    child[key] = os.path.realpath(root, strict=True)
                except OSError:
                    pass  # Preserve the configured override for normal discovery diagnostics.
    if family in ("codex", "agy") and platform == "win32":
        from coordinator_core.codex_runner.codex_spawn_env import place_installed_pwsh
        path_key = next((k for k in environ if k.upper() == "PATH"), None)
        if path_key is not None:
            inherited = environ[path_key]
            shaped = place_installed_pwsh({"PATH": inherited}, environ, windows=True)["PATH"]
            if shaped != inherited:
                child["PATH"] = shaped
    if family in ("agy", "muse", "claude"):
        base = {k: v for k, v in environ.items() if k.upper() != "PATH"}
        if "PATH" in child:
            base["PATH"] = child["PATH"]
        else:
            base.update({k: v for k, v in environ.items() if k.upper() == "PATH"})
        child["PATH"] = _with_settings_bin(base)
    if prepare_only:
        check = [_python(), str(Path(__file__).resolve()), "--exit-check", "--session-id", sid]
        print(json.dumps({"argv": cmd, "session_id": sid, "environment": child, "exit_check": check,
                          **({"seed_argv": seed} if seed else {})}))
        return 0
    if family == "claude":
        state, theirs, note = _daemon_settings_home(runner, platform, cli)
        if note:
            print(f"headless-em-launch: {note}; proceeding", file=sys.stderr)
        refusal = _daemon_home_refusal(state, theirs, child[_HOME_KEY])
        if refusal:
            print(refusal, file=sys.stderr)
            return REFUSED
        bg_env = {k: v for k, v in environ.items() if k.upper() not in (*_CLAUDE_INHERITED, "PATH")}
        return _run_bg(cmd, cwd=cwd, env={**bg_env, **child}, runner=runner, name=name, seed=seed)
    if family == "agy" and any(a == "-p" or a.startswith("--print") for a in cmd):
        from coordinator_core.codex_runner.agy_spawn_env import cleanup_agy_child, safe_shape_reason, shape_agy_child

        agy_env = {**environ, **child}
        try:
            agy_ctx = shape_agy_child(
                agy_env,
                repo_root=Path(cwd or os.getcwd()),
                profile="code",
                keep_em_doctrine=True,
                environ=environ,
                platform=platform,
            )
        except OSError:
            print(json.dumps({"refused": "agy_home_shape", "reason": safe_shape_reason(None)}), file=sys.stderr)
            return REFUSED
        try:
            if agy_ctx.status == "skipped":
                print(json.dumps({"refused": "agy_home_shape", "reason": safe_shape_reason(agy_ctx.reason)}), file=sys.stderr)
                return REFUSED
            code, tampered = _run_agy_guarded(cmd, agy_env, spawn_captured, cwd=cwd, spawn=spawn)
        finally:
            cleanup_agy_child(agy_ctx)
        if tampered:
            print(json.dumps({"refused": "agy_grant_tamper", "paths": tampered}), file=sys.stderr)
            return REFUSED
    elif allocation is not None:
        try:
            code = _spawn_codex_events(cmd, {**environ, **child}, allocation=allocation, issued_deadline=bound)
        except DeadlineRefused as exc:
            print(f"headless-em-launch: refused: {exc}", file=sys.stderr)
            return REFUSED
    elif family == "muse":
        muse_env = {key: value for key, value in environ.items() if key.upper() != _MUSE_CARD_SESSION_ENV}
        muse_env.update(child)
        if spawn is _spawn:
            if muse_startup_card:
                muse_env[_MUSE_CARD_SESSION_ENV] = sid
            code = _spawn_muse_events(cmd, muse_env)
        else:
            code = spawn(cmd, muse_env)
    elif family == "codex" and extra and extra[0] in _CODEX_SUBCOMMANDS and "--json" in extra and spawn is _spawn:
        code = _spawn(cmd, {**environ, **child}, codex_events=True)
    elif family == "agy" and cwd and spawn is _spawn:
        code = _spawn(cmd, {**environ, **child}, cwd=cwd)
    else:
        code = spawn(cmd, {**environ, **child})
    gate = exit_check(sid, cwd, open_runs=open_runs)
    return gate if code == 0 else code


def resume_mint(receipt: Path, expected: str, cwd: Path, *, receipt_sha256: str | None = None,
                expected_session: str | None = None, backend: str | None = None) -> int:
    """Resume a saved submit from an existing EM, on the backend the mint records (legacy receipts: codex).

    The caller supplies the trusted digest. `backend` (or the mint's recorded backend) selects the
    fire route, the script suffix and the expected-session provider; an explicit caller backend that
    differs from the recorded one is refused by the issued-continuation check below.
    """
    from coordinator_core.invoke.__main__ import _dispatch_argv
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.op import guard_against_fired_drift
    from coordinator_core.ops.workflow_fire.authority import require_fire_authority

    try:
        marker = _worker_marker(os.environ)
        if marker:
            raise ValueError(f"worker cannot resume a host EM mint ({marker})")
        # getcwd already identifies the physical working directory. Rewalking
        # its ancestors can require metadata access outside the issued workspace.
        current = Path.cwd()
        in_workspace = cwd.absolute() == current
        repo = current if in_workspace else cwd.resolve(strict=True)
        raw = receipt.read_bytes()
        if receipt_sha256 is not None:
            from hashlib import sha256
            if sha256(raw).hexdigest() != receipt_sha256:
                raise ValueError("submit reply differs from the host-pinned receipt")
        reply = json.loads(raw)
        mint = reply.get("result")
        if reply.get("jsonrpc") != "2.0" or not isinstance(mint, dict) or "error" in reply:
            raise ValueError("expected the original JSON-RPC submit reply")
        if mint.get("fire") is not None or mint.get("refused"):
            raise ValueError("submit already has a fire disposition; reconcile the original request")
        error = mint.get("fire_error")
        if error is not None and not (isinstance(error, str) and error.startswith("SandboxedSpawnRefused:")):
            raise ValueError("submit dispatch is unconfirmed; reconcile before starting")
        run_id = mint.get("run_id")
        if not isinstance(run_id, str) or not safe_id(run_id):
            raise ValueError("invalid minted run ID")
        issued = mint.get("fire_params")
        recorded = backend or (issued.get("backend") if isinstance(issued, dict) else None) or mint.get("backend") or "codex"
        script = None
        for suffix in (".workflow.mjs", ".workflow.js"):
            relative_script = Path("scratch", "warp", run_id + suffix)
            try:
                candidate = (relative_script if in_workspace else repo / relative_script).resolve(strict=True)
            except OSError:
                continue
            if candidate.is_relative_to(repo) and str(candidate) == mint.get("script_path"):
                script = candidate
                break
        if script is None:
            raise ValueError("script differs from the selected repository and run")
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or mint.get("sha256") != expected:
            raise ValueError("submit digest differs from the selected digest")
        guard_against_fired_drift(script, expected)
        stage = json.loads((repo / "state" / "warp" / run_id / "run-stage.json").read_bytes())
        if stage.get("stage") != "minted":
            raise ValueError("run has advanced; reconcile the original fire")
        args = mint.get("fire_args", {})
        if not isinstance(args, dict) or args.get("repoRoot", str(repo)) != str(repo):
            raise ValueError("minted workflow arguments name a different repository")
        if isinstance(stage.get("backend"), str) and stage["backend"]:
            recorded = recorded if backend else stage["backend"]
        params = dict(run_id=run_id, script_path=str(script), expected=expected, args=args,
                      backend=recorded, executor="headless")
        if "fire_params" in mint:
            issued = mint["fire_params"]
            if not isinstance(issued, dict) or any(
                issued.get(key, {} if key == "args" else None) != value for key, value in params.items()
            ):
                raise ValueError("issued continuation differs from the retained run, script, arguments or route")
            for key in ("private_engine", "notify_to"):
                if key in issued:
                    if receipt_sha256 is None:
                        raise ValueError("pin the original submit reply with --receipt-sha256 to retain its dispatch settings")
                    params[key] = issued[key]
        if not args.get("runToken"):
            from coordinator_core.ops.dispatch_emit import minted_run

            token = minted_run._start_token(repo, run_id, script.relative_to(repo).as_posix())
            if not token:
                raise ValueError(f"run {run_id} has no bindable run token (claimed or spent); "
                                 f"refresh it: dispatch.minted_run {{\"run_id\":\"{run_id}\",\"action\":\"refresh\"}}")
            params["args"] = {**args, "runToken": token}
        principal = require_fire_authority(str(script), expected, cwd=str(repo), native=True, backend=recorded)
        if principal.role != "em" or not principal.session_id:
            if principal.grant_verified:
                from coordinator_core.ops.workflow_fire.headless_em_grant import registered_launch_thread
                thread = registered_launch_thread(principal.env, principal.session_id, str(repo))
                if thread:
                    raise ValueError(f"run {run_id} remains minted: native EM {thread} matches the launch grant; "
                                     "host dispatch requires independent host authorization")
                raise ValueError(
                    f"run {run_id} remains minted: launcher grant verified, invoking session lacks "
                    "a live host EM registration. Resume the saved receipt from a host EM registered "
                    "in this installation."
                )
            raise ValueError("resume requires a registered host EM")
        if expected_session is not None:
            from coordinator_core.session.external_registry import lookup

            if principal.session_id != expected_session:
                raise ValueError("invoking EM differs from the host-selected session")
            row = lookup(principal.session_id)
            if (not row or row.get("role") != "em" or row.get("provider") != recorded
                    or not os.path.samefile(row["cwd"], repo)):
                raise ValueError(f"host-selected {recorded} EM has no live registration in the issued workspace")
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        print(f"headless-em-launch: {exc}", file=sys.stderr)
        return REFUSED

    params["caller_session_id"] = principal.session_id
    stdout, stderr, code = _dispatch_argv(["workflow.fire", json.dumps(params), "--repo", str(repo)], str(repo))
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)
    if code:
        return code
    try:
        fire = json.loads(stdout)["result"]
        if isinstance(fire, dict) and re.fullmatch(r"[0-9a-f]{32}", str(fire.get("fire_id", ""))):
            if fire.get("run_id") == run_id and fire.get("script_sha256") == expected:
                return 0
            print(f"headless-em-launch: fire receipt does not match the retained run {run_id} "
                  "and script digest; reconcile the returned fire ID before retrying", file=sys.stderr)
            return REFUSED
    except (KeyError, TypeError, ValueError):
        pass
    print("headless-em-launch: workflow.fire returned no fire ID; reconcile the saved run", file=sys.stderr)
    return REFUSED


def main(argv=None, **kw):
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_engine_on_path

    require_engine_on_path(__file__)
    args = list(sys.argv[1:] if argv is None else argv)
    if args in ([], ["--help"], ["-h"]):
        print(__doc__)
        return 0 if args else REFUSED
    if "--" in args:
        i = args.index("--")
        args, extra = args[:i], args[i + 1:]
    else:
        extra = []
    if "--resume-mint" in args:
        parser = argparse.ArgumentParser(prog="headless-em-launch")
        parser.add_argument("--resume-mint", required=True, type=Path)
        parser.add_argument("--expected", required=True)
        parser.add_argument("--receipt-sha256")
        parser.add_argument("--expected-session")
        parser.add_argument("--backend")
        parser.add_argument("--cwd", required=True, type=Path)
        ns = parser.parse_args(args)
        if extra:
            parser.error("--resume-mint takes no child command")
        return resume_mint(ns.resume_mint, ns.expected, ns.cwd, receipt_sha256=ns.receipt_sha256,
                           expected_session=ns.expected_session, backend=ns.backend)
    if "--exit-check" in args:
        ck = argparse.ArgumentParser(prog="headless-em-launch", add_help=False)
        ck.add_argument("--exit-check", action="store_true")
        ck.add_argument("--session-id")
        ck.add_argument("--cwd")
        cn = ck.parse_args(args)
        if not cn.session_id:
            print("headless-em-launch: --exit-check requires --session-id", file=sys.stderr)
            return REFUSED
        return exit_check(cn.session_id, cn.cwd, open_runs=kw.get("open_runs"))
    ap = argparse.ArgumentParser(prog="headless-em-launch", add_help=False)
    ap.add_argument("family", choices=FAMILIES)
    ap.add_argument("--session-id")
    ap.add_argument("--prepare-only", action="store_true")
    ap.add_argument("--issued-submit", type=Path, help="host-owned canonical params for one default-fire submit")
    ap.add_argument("--issued-deadline-fd", type=int)
    ap.add_argument("--native-executable")
    ap.add_argument("--muse-startup-card", action="store_true")
    ap.add_argument("--name")
    ap.add_argument("--resume")
    ap.add_argument("--cwd")
    ns = ap.parse_args(args)
    if ns.muse_startup_card and "--muse-startup-card" not in args:
        ap.error("spell --muse-startup-card in full")
    return launch(ns.family, extra, session_id=ns.session_id, prepare_only=ns.prepare_only,
                  native_executable=ns.native_executable, name=ns.name, resume=ns.resume,
                  cwd=ns.cwd, issued_submit=ns.issued_submit, issued_deadline_fd=ns.issued_deadline_fd,
                  muse_startup_card=ns.muse_startup_card, **kw)


if __name__ == "__main__":
    sys.exit(main())
