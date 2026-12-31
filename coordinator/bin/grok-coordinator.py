#!/usr/bin/env python3
"""Parent for a Grok session that receives Unimatrix agent mail.

Bare `grok` is unchanged. `coordinator-grok` and `grok-coordinator` stay the
parent, default to `grok --dangerously-skip-permissions` when the handbrake is off
(`_launch_defaults.handbrake_off`) and `--permission-mode auto` otherwise, and drop a leading
`--coordinator` so a wrapper can pass that flag through. When the child
appears in active_sessions.json, this process holds that session's agent
inbox until the child exits. Mail waits on the shown spool for the live
session to read; no `grok -p` resume and no keystrokes are spawned for it.

`grok-coordinator -p TEXT` and `--single TEXT` run one headless turn.
JSON output supplies the session to mark. That path does not listen.

`--login NAME` starts Grok under that login, `--login auto` under the one with most allowance left
(`subscription-allowance logins` lists them). Without it the login is Grok's own, or the default set there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path


def grok_binary() -> str:
    found = shutil.which("grok")
    if not found:
        raise SystemExit("grok-coordinator: grok is not on PATH")
    return found


INSTALL_CLASS = False  # launches Grok; refreshes only the plugin copy Grok loads

_VALUE_OPTIONS = frozenset("""
    --add-dir --agent --agents --allow --allowedTools --allowed-tools --cwd --debug-file
    --deny --disallowedTools --disallowed-tools --json-schema --leader-socket -m --model
    --max-turns --output-format --permission-mode --prompt-file --prompt-json
    --reasoning-effort --effort --rules -s --session-id --sandbox --system-prompt-file
    --system-prompt-override --system-prompt --tools --worktree-ref --ref
""".split())
_SINGLE_OPTIONS = {"-p", "--single", "--prompt-file", "--prompt-json"}
_STREAM_FORMATS = {"streaming-json", "streaming-messages-json"}
_PERMISSION_OPTIONS = {
    "--permission-mode", "--always-approve", "--dangerously-skip-permissions",
    "--allow", "--allowedTools", "--allowed-tools", "--deny", "--disallowedTools",
    "--disallowed-tools", "--tools", "--sandbox",
}


def _launch_options(argv: list[str]) -> tuple[list[str], dict[str, str | None]]:
    """Keep native argv intact and identify options before the literal tail."""
    extra = []
    options = {}
    args = iter(range(len(argv)))
    for index in args:
        arg = argv[index]
        if arg == "--":
            extra.extend(argv[index:])
            break
        if arg == "--coordinator":
            continue
        extra.append(arg)
        name, equals, value = arg.partition("=")
        if not name.startswith("-"):
            continue
        if len(arg) > 2 and arg[:2] in ("-m", "-p"):
            options[arg[:2]] = arg[2:].removeprefix("=")
            continue
        following = argv[index + 1] if index + 1 < len(argv) else None
        if equals:
            options[name] = value
        elif name in _VALUE_OPTIONS or (
            name in ("-p", "--single", "-r", "--resume", "-w", "--worktree")
            and following is not None and not following.startswith("-")
        ):
            if following is not None and following != "--":
                extra.append(following)
                next(args)
            options[name] = following
        else:
            options[name] = None
    return extra, options


def _plan_flags(options: dict[str, str | None]) -> list[str]:
    """Plan-role model and effort, unless the caller already set them.

    The catalogue lives in coordinator_core. A copy of this file launched outside the
    repo keeps the CLI default rather than inventing an id.
    """
    root = Path(__file__).resolve().parents[2]
    catalogue = root / "coordinator_core" / "agent_pipe" / "model_tiers.py"
    if catalogue.is_file() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from coordinator_core.agent_pipe.model_tiers import GROK_EM_EFFORT, LAUNCH_TIERS, resolve
    except Exception:
        return []
    flags: list[str] = []
    if options.keys().isdisjoint({"--model", "-m"}):
        flags += ["--model", resolve("grok", LAUNCH_TIERS["em"])[1]]
    if options.keys().isdisjoint({"--reasoning-effort", "--effort"}):
        flags += ["--reasoning-effort", GROK_EM_EFFORT]
    return flags


DEFAULT_CONTEXT_WINDOW = 500_000
CONTEXT_WINDOW_ENV = "GROK_COORDINATOR_CONTEXT_WINDOW"


def _argv_model(argv: list[str]) -> str | None:
    _, options = _launch_options(argv)
    return options.get("--model") or options.get("-m")


def ensure_context_window(home, argv: list[str], environ=None) -> bool:
    """Make grok's config pick the 500k window for the launch model; True when it appended the key.

    grok has no window flag, and its GROK_CONFIG overlay drops `[model.<id>]` tables, so the only
    launch-time selector is `[model."<id>"] context_window` in `<grok home>/config.toml`. Any
    `[model.<id>]` table already there is the caller's choice and stays. A model whose cached
    `context_windows` lacks the size is left on grok's default. `GROK_COORDINATOR_CONTEXT_WINDOW`
    names another listed size, or `default` to skip.
    """
    import tomllib

    env = os.environ if environ is None else environ
    want = env.get(CONTEXT_WINDOW_ENV, "").strip().lower()
    if want == "default":
        return False
    try:
        size = int(want) if want else DEFAULT_CONTEXT_WINDOW
    except ValueError:
        return False
    home = Path(home)
    config = home / "config.toml"
    try:
        text = config.read_text(encoding="utf-8") if config.is_file() else ""
        parsed = tomllib.loads(text)
        model = _argv_model(argv) or (parsed.get("models") or {}).get("default")
        if not isinstance(model, str) or not model:
            return False
        if model in (parsed.get("model") or {}):
            return False
        cache = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        windows = cache["models"][model]["info"]["context_windows"]
        if size not in windows:
            return False
        block = f'\n[model."{model}"]\ncontext_window = {size}\n'
        tmp = config.with_name(config.name + ".tmp")
        tmp.write_text(text + block, encoding="utf-8")
        tmp.replace(config)
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


ARMING_PROMPT = "Unimatrix mail link check. Reply with the single word ready."
_RESUME_OPTIONS = {"-r", "--resume", "-c", "--continue"}


def _caller_owns_prompt(extra: list[str], options: dict[str, str | None]) -> bool:
    """True when `extra` carries a positional (a prompt or subcommand), a resume, or a continue."""
    if options.keys() & _RESUME_OPTIONS or any(a[:2] in _RESUME_OPTIONS for a in extra if a[:1] == "-" and a[:2] != "--"):
        return True
    skip = False
    for arg in extra:
        if skip:
            skip = False
        elif arg == "--" or not arg.startswith("-"):
            return True
        else:
            name, equals, _ = arg.partition("=")
            skip = not equals and name in _VALUE_OPTIONS
    return False


def interactive_argv(binary: str, extra: list[str], *, enroll: bool = False, tty: bool = False) -> list[str]:
    """TUI launch. No -p and no -r. Extra args are the caller's.

    An enrolled launch on a terminal with no caller prompt, subcommand or resume ends with ARMING_PROMPT:
    its first Stop is what asks the session to start the mail watcher."""
    _, options = _launch_options(extra)
    argv = [binary, *_launch_defaults(options), *extra]
    if enroll and tty and not _caller_owns_prompt(extra, options):
        argv.append(ARMING_PROMPT)
    return argv


def _handbrake_off() -> bool:
    """The installer's handbrake answer; a copy of this file without `_launch_defaults.py` beside it reads as handbrake on."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from _launch_defaults import handbrake_off
    except ImportError:
        return False
    return handbrake_off()


def _launch_defaults(options: dict[str, str | None]) -> list[str]:
    defaults = _plan_flags(options)
    if options.keys().isdisjoint(_PERMISSION_OPTIONS):
        defaults[:0] = ["--dangerously-skip-permissions"] if _handbrake_off() else ["--permission-mode", "auto"]
    return defaults


def headless_argv(binary: str, cwd: str, text: str) -> list[str]:
    """One headless turn. The json stdout names the session to mark."""
    return _headless_argv(binary, cwd, ["-p", text], {})


def _headless_argv(binary: str, cwd: str, extra: list[str], options: dict[str, str | None]) -> list[str]:
    defaults = _launch_defaults(options)
    if "--cwd" not in options:
        defaults.extend(("--cwd", cwd))
    if "--output-format" not in options:
        defaults.extend(("--output-format", "json"))
    return [binary, *defaults, *extra]


def session_for_pid(rows, pid: int, *, eligible=None) -> dict | None:
    """The live registry row for this pid, else None.

    A resumed Grok keeps the process pid and appends a row. The latest
    ``opened_at`` wins, and a missing stamp loses to a later row.
    """
    if not isinstance(rows, list):
        return None
    found = None
    found_key = None
    for index, row in enumerate(rows):
        if not (isinstance(row, dict) and row.get("pid") == pid and isinstance(row.get("session_id"), str)):
            continue
        if eligible is not None and not eligible(row):
            continue
        opened = row.get("opened_at")
        key = (opened if isinstance(opened, str) else "", index)
        if found is None or key >= found_key:
            found, found_key = row, key
    return found


def load_grok_adapter() -> object:
    """The adapter beside this script, else the installed peer facade."""
    import importlib
    bin_dir = Path(__file__).resolve().parent
    if (bin_dir / "_unimatrix" / "adapters" / "grok.py").is_file():
        if str(bin_dir) not in sys.path:
            sys.path.insert(0, str(bin_dir))
        return importlib.import_module("_unimatrix.adapters.grok")
    new, legacy = Path.home() / ".agent-coordinator-settings", Path.home() / ".coordinator-claude-settings"
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override and not (new.exists() and os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(str(legacy)))):
        path = Path(override)
    else:
        path = legacy if legacy.exists() and not new.exists() else new
    path = path / "unimatrix" / "unimatrix-peer-grok.py"
    import importlib.util
    spec = importlib.util.spec_from_file_location("unimatrix_peer_grok_coordinator", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"grok-coordinator: cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def strip_coordinator(argv: list[str]) -> list[str]:
    """Drop `--coordinator`. The real grok binary does not know that flag."""
    return _launch_options(argv)[0]


STOP_HOOK_CMD = "unimatrix-grok-stop.cmd"


def _write_if_changed(path: Path, text: str) -> None:
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def _console_python() -> str:
    """The console interpreter: a `pythonw` parent would give the hook no stdin."""
    exe = Path(sys.executable)
    console = exe.with_name(exe.name.replace("pythonw", "python"))
    return str(console if console.is_file() else exe)


def ensure_stop_hook(home, command: str | None = None) -> Path:
    """Write the Stop and PostToolUse hooks grok loads from `<grok home>/hooks`. Same bytes stay put.

    Trap: Grok on Windows runs a hook command through PowerShell, which opens a bare `.py` with its
    file-type app and refuses it. A path-only `.cmd` beside the hook file runs the console python
    on the script with stdin inherited; quoting stays inside the `.cmd`, never in `command`."""
    hooks = Path(home) / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    if command is None:
        script = Path(__file__).resolve().parent / "unimatrix-grok-stop.py"
        if os.name == "nt":
            wrapper = hooks / STOP_HOOK_CMD
            q = lambda v: '"' + str(v).replace("%", "%%") + '"'
            _write_if_changed(wrapper, f"@echo off\r\n{q(_console_python())} {q(script)}\r\n")
            command = str(wrapper)
        else:
            command = str(script)
    entry = [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]
    body = json.dumps({"hooks": {"Stop": entry, "PostToolUse": entry}}, indent=2) + "\n"
    path = hooks / "unimatrix-agent-mail.json"
    _write_if_changed(path, body)
    return path


def register_host_binding(session_id: str) -> bool:
    """Write the engine's host-sessions/grok row for the interactive child; False when the engine or evidence is absent.

    A copy launched outside the repo has no engine, so the fire gate's own adopt leg stays the fallback."""
    root = Path(__file__).resolve().parents[2]
    if (root / "coordinator_core").is_dir() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from coordinator_core.session import core, external_registry
        sid = core.canonical_session_env_value("GROK_SESSION_ID", session_id)
        return external_registry.adopt_grok_session(sid, {"GROK_SESSION_ID": session_id}) is not None
    except Exception:
        return False


def _hold_inbox(mod, child_pid: int, stop: threading.Event) -> None:
    """Bind the child's host row, then listen until it exits.

    Mail waits in `pending/` until a turn carrying it starts; the live root is never marked resumable.
    """
    home = mod.grok_home()
    registry = home / "active_sessions.json"
    while not stop.is_set():
        try:
            rows = json.loads(registry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = []
        row = session_for_pid(rows, child_pid, eligible=lambda r: not mod.native_subagent(
            home, r.get("cwd") or os.getcwd(), r["session_id"]))
        if row is not None:
            session_id = row["session_id"]
            register_host_binding(session_id)

            inbox = mod.AgentInbox(home, session_id, on_line=None)
            inbox.start()
            stop.wait()
            inbox.stop()
            return
        stop.wait(0.4)


def bind_kill_on_close(pid: int) -> int | None:
    """Windows: put `pid` in a job that kills it when this process's last handle to the job closes.

    Returns the job handle (keep it referenced for the process lifetime) or None off Windows or
    when the job cannot be made. The OS closes the handle when this process dies, however it dies,
    so grok never outlives the python that holds its inbox.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    proc = k32.OpenProcess(0x0001 | 0x0100, 0, pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
    ok = bool(proc) and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
        and k32.AssignProcessToJobObject(job, proc)
    if proc:
        k32.CloseHandle(proc)
    if not ok:
        k32.CloseHandle(job)
        return None
    return job


def _live_session_ids(home) -> set[str]:
    try:
        rows = json.loads((Path(home) / "active_sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(r.get("session_id")) for r in rows if isinstance(r, dict) and r.get("session_id")}


def sweep_tmp_sessions(cwd, live_ids: set[str], drive_root=None) -> int:
    """Remove grok's empty per-session dirs at `<cwd drive>/tmp/sessions/<id>`; returns how many went.

    Trap: grok writes a POSIX "/tmp/sessions/<sid>" for each session and subagent, and Windows resolves
    it to the ROOT of the cwd's drive (`<drive>/tmp/sessions/<sid>`), never cleaning it. grok documents no
    setting for that dir, so the launcher sweeps it. Only empty trees of dead ids are removed: rmdir
    refuses a non-empty dir, so content grok wrote is never deleted."""
    tmp = Path(drive_root or Path(cwd).anchor or "/") / "tmp"
    root = tmp / "sessions"
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    gone = 0
    for entry in entries:
        if entry.name in live_ids or not entry.is_dir(follow_symlinks=False):
            continue
        for dirpath, _dirs, _files in sorted(os.walk(entry.path, topdown=False), key=lambda w: -len(w[0])):
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
        gone += not os.path.exists(entry.path)
    for d in (root, tmp):
        try:
            os.rmdir(d)  # only when nothing else lives there
        except OSError:
            break
    return gone


def run_interactive(extra: list[str]) -> int:
    mod = load_grok_adapter()
    enroll = not mod.coordinator_worker()
    if enroll:
        ensure_stop_hook(mod.grok_home())
    tty = all(s is not None and s.isatty() for s in (sys.__stdin__, sys.__stdout__))
    argv = interactive_argv(grok_binary(), extra, enroll=enroll, tty=tty)
    ensure_context_window(mod.grok_home(), argv[1:])
    try:
        return _run_interactive(mod, argv, enroll)
    finally:
        sweep_tmp_sessions(os.getcwd(), _live_session_ids(mod.grok_home()))


def _inherit_redirected_stdio() -> dict[str, int]:
    if os.name != "nt":
        return {}
    streams = (sys.__stdin__, sys.__stdout__, sys.__stderr__)
    if all(stream is not None and stream.isatty() for stream in streams):
        return {}
    return {
        name: fd for fd, (name, stream) in enumerate(zip(("stdin", "stdout", "stderr"), streams))
        if stream is not None
    }


def _spawn_admission() -> object:
    """The `_unimatrix.spawn_admission` module beside this script."""
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix import spawn_admission

    return spawn_admission


def _run_interactive(mod, argv: list[str], enroll: bool) -> int:
    os.environ.pop("COORDINATOR_STATUS_BAR_OWNED", None)
    stdio = _inherit_redirected_stdio()
    spawn_admission = _spawn_admission()
    admission = spawn_admission.admit_before_spawn("grok-coordinator-session", 1.5)
    if not admission.admitted:
        print(f"grok-coordinator: not admitted: {admission.reason}", file=sys.stderr)
        return 1
    child = subprocess.Popen(argv, creationflags=0, **stdio)  # popup-intentional-last-resort: grok shares the invoking console
    spawn_admission.register_spawn(admission, child)
    job = bind_kill_on_close(child.pid)  # the handle must outlive this call: closing it kills grok
    if job is None and os.name == "nt" and not stdio:
        print("grok-coordinator: kill-on-exit job not bound; grok may outlive its inbox holder", file=sys.stderr)
    if not enroll:
        try:
            return child.wait()
        finally:
            spawn_admission.release_spawn(admission, child)
    stop = threading.Event()
    watcher = threading.Thread(target=_hold_inbox, args=(mod, child.pid, stop), daemon=True)
    watcher.start()
    try:
        return child.wait()
    finally:
        stop.set()
        watcher.join(timeout=2)
        spawn_admission.release_spawn(admission, child)


def run_headless(text: str) -> int:
    return _run_headless(["-p", text], {})


def _run_headless(extra: list[str], options: dict[str, str | None]) -> int:
    mod = load_grok_adapter()
    home = mod.grok_home()
    launch_cwd = os.getcwd()
    cwd = os.path.abspath(options.get("--cwd") or launch_cwd)
    argv = _headless_argv(grok_binary(), launch_cwd, extra, options)
    ensure_context_window(home, argv[1:])
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stdio = _inherit_redirected_stdio()
    output_format = options.get("--output-format", "json")
    record = None
    spawn_admission = _spawn_admission()
    admission = spawn_admission.admit_before_spawn("grok-coordinator-headless", 1.5)
    if not admission.admitted:
        print(f"grok-coordinator: not admitted: {admission.reason}", file=sys.stderr)
        return 1
    if output_format in _STREAM_FORMATS:
        stdio["stdout"] = subprocess.PIPE
        with subprocess.Popen(argv, cwd=launch_cwd, creationflags=hidden, **stdio) as child:
            spawn_admission.register_spawn(admission, child)
            try:
                for line in child.stdout:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                    if record is None and mod.session_id_from_launch(line):
                        record = line
                code = child.wait()
            finally:
                spawn_admission.release_spawn(admission, child)
    else:
        spawn_admission.register_spawn(admission, os.getpid())
        try:
            proc = subprocess.run(argv, cwd=launch_cwd, stdin=stdio.get("stdin"), capture_output=True,
                                  creationflags=hidden)
        finally:
            spawn_admission.release_spawn(admission, os.getpid())
        if proc.stdout:
            sys.stdout.buffer.write(proc.stdout)
        if proc.stderr:
            sys.stderr.buffer.write(proc.stderr)
        if output_format == "json":
            record = proc.stdout
        code = proc.returncode
    sweep_tmp_sessions(cwd, _live_session_ids(home))
    if code == 0 and record:
        mod.record_launch(home, record, cwd)
    return code


def refresh_plugin_copy() -> None:
    """Bring the plugin copy Grok loads up to date with its enrolled source.

    Never raises and never writes stdout; a fault is one stderr line and the launch goes on.
    """
    root = Path(__file__).resolve().parents[2]
    if (root / "coordinator_core").is_dir() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    what = "plugin copy refresh did not run"
    try:
        from coordinator_core.install import host_install_grok

        what = "plugin copy not refreshed"
        result = host_install_grok.refresh_managed_plugin()
        if result is None or result.ok:
            return
        fault = "; ".join(result.notes)
    except Exception as exc:
        fault = f"{type(exc).__name__}: {exc}"
    print(f"grok-coordinator: {what}: {' '.join(fault.split())}", file=sys.stderr)


def take_login(argv: list[str]) -> list[str]:
    """Drop `--login NAME|auto` and point this launch at that login's home."""
    root = Path(__file__).resolve().parents[2]
    if (root / "coordinator_core").is_dir() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    asked = any(arg == "--login" or arg.startswith("--login=") for arg in argv)
    try:
        from coordinator_core.subscriptions import login_choice
    except ImportError as exc:
        if asked:
            raise SystemExit(f"grok-coordinator: --login needs a newer engine: {exc}") from exc
        return argv
    before = os.environ.get("GROK_HOME")
    rest = login_choice.apply("grok", argv, "grok-coordinator")
    if os.environ.get("GROK_HOME") != before:
        try:
            fault = login_choice.ensure_grok_plugin()
        except Exception as exc:  # noqa: BLE001 -- a launch without the plugin beats no launch
            fault = f"{type(exc).__name__}: {exc}"
        if fault:
            print(f"grok-coordinator: this login has no coordinator plugin: {' '.join(fault.split())}", file=sys.stderr)
    return rest


def main(argv: list[str] | None = None) -> int:
    extra, options = _launch_options(take_login(sys.argv[1:] if argv is None else argv))
    if options.keys() & {"-v", "--version", "-h", "--help"}:
        return subprocess.call([grok_binary(), *extra], creationflags=0, **_inherit_redirected_stdio())  # popup-intentional-last-resort: grok shares the invoking console
    refresh_plugin_copy()
    if options.keys() & _SINGLE_OPTIONS:
        return _run_headless(extra, options)
    return run_interactive(extra)


if __name__ == "__main__":
    raise SystemExit(main())
