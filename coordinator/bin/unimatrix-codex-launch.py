#!/usr/bin/env python3
"""Start a verified Sol EM on its own private app-server, or attach an explicit model launch with --remote.

Using this launcher is NOT required for peer messaging. A plain `codex` TUI started without
--remote and without a peers.json entry is handed to by the router through the queue route (queued, not seen);
explicit model launches add a live turn start through the daemon's control socket
(unimatrix-peer-codex.py), which an attached TUI renders. A standard interactive EM launch
(no subcommand, or resume/fork) on a terminal, on POSIX, attaches to a private app-server whose
life is the TUI's, started with the launch environment so its SessionStart observer inherits the
expected model; it never touches the shared daemon. On Windows an interactive launch attaches to the
app-server for its own launch directory: one detached app-server per directory on a loopback ws port
(recorded under the Codex home, cap applied at daemon start), started in that directory so its threads
record it as their cwd.
On Windows a resume with no explicit effort gets no launcher profile, so Codex restores the recorded
model and effort. An explicit effort on `resume <session id>` is applied alongside that session's
last recorded model, and is dropped with a notice when the model cannot be established. A model the
caller names (option or own profile) stands in for the recorded one, on any form of resume.
On Windows a launch first rewrites config paths a Codex app update deleted, and attaches to a live
app-server only if it started under the Codex package the config names now (or the config names
none); a replaced server is left running.
Non-interactive subcommands, non-TTY streams, options codex refuses with --remote, and a failed
start run codex embedded (SessionStart fires at the first prompt, the session title cannot be
set). An explicit --remote endpoint is passed through unchanged. If the daemon cannot start, an explicit model launch runs plain.
Usage: unimatrix-codex-launch.py [codex args...]   (--help prints this text)

Socket: $CODEX_APP_SERVER_SOCK, else the Codex default. A default socket is brought up with
`codex app-server daemon start`; an overridden one with a detached `codex app-server --listen
unix://<sock>`. Registration happens in the SessionStart hook, not here.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from types import ModuleType

HERE = Path(__file__).resolve().parent
READY_SECONDS = 20
EXPECTED_MODEL_ENV = "COORDINATOR_CODEX_EXPECTED_MODEL"
EFFORT_KEY = "model_reasoning_effort"
_EFFORT_VALUES = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _session_server() -> "ModuleType":
    """The engine's codex session_server module, with the engine on sys.path first."""
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.codex_status import session_server
    return session_server


def load_sibling(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def daemon_live(sock):
    """True when something accepts connections on the unix socket."""
    if not hasattr(socket, "AF_UNIX") or not os.path.exists(sock):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(sock)
        return True
    except OSError:
        return False
    finally:
        s.close()


def daemon_argv(codex, sock, default_sock, concurrency=None) -> tuple[list[str], bool]:
    """argv that brings the daemon up on `sock` with the `concurrency` cap (None: the engine default), and whether it must be detached."""
    if concurrency is None:
        concurrency = _session_server().CONCURRENCY_DEFAULT
    if sock == default_sock:
        return [codex, "app-server", "daemon", "start", "-c", concurrency], False
    return [codex, "app-server", "-c", concurrency, "--listen", f"unix://{sock}"], True


def split_concurrency(args) -> tuple[list[str], str | None]:
    """(args without the caller's concurrency `-c`, that setting's `key=value` or None); only options before `--`."""
    end = args.index("--") if "--" in args else len(args)
    kept, value, i = [], None, 0
    while i < end:
        arg = args[i]
        if arg in ("-c", "--config") and i + 1 < end:
            setting, step = args[i + 1], 2
        elif arg.startswith("--config="):
            setting, step = arg[len("--config="):], 1
        elif arg.startswith("-c") and not arg.startswith("--") and len(arg) > 2:
            setting, step = arg[2:].lstrip("="), 1
        else:
            kept.append(arg)
            i += 1
            continue
        if setting.split("=", 1)[0].strip() == _session_server().CONCURRENCY_KEY:
            value = setting.strip()
        else:
            kept.extend(args[i:i + step])
        i += step
    return kept + args[end:], value


def ensure_daemon(codex, sock, default_sock, run=subprocess.run, popen=subprocess.Popen,
                  live=daemon_live, sleep=time.sleep, ready_seconds=READY_SECONDS,
                  concurrency=None) -> bool:
    """Start the daemon when none is live; raise RuntimeError if it is not accepting in time.

    A daemon already live keeps the cap it started with; `concurrency` applies only to a daemon this call starts."""
    if live(sock):
        return False
    argv, detach = daemon_argv(codex, sock, default_sock, concurrency)
    if detach:
        popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              start_new_session=True)
    else:
        done = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"{' '.join(argv)} failed: {(done.stderr or done.stdout or '').strip()}")
    deadline = time.monotonic() + ready_seconds
    while time.monotonic() < deadline:
        if live(sock):
            return True
        sleep(0.25)
    raise RuntimeError(f"app-server not accepting on {sock} after {ready_seconds}s")


WS_HOST = "127.0.0.1"


def ws_port_file(codex_home, cwd) -> Path:
    """The port file under `codex_home` for the ws app-server serving launch directory `cwd`: one file, so one server, per directory."""
    return _session_server().directory_port_file(codex_home, cwd)


def ws_live(port) -> bool:
    """True when something accepts TCP connections on the loopback `port`."""
    try:
        with socket.create_connection((WS_HOST, port), timeout=2):
            return True
    except OSError:
        return False


def free_loopback_port() -> int:
    """A port the OS reports free on the loopback interface right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((WS_HOST, 0))
        return s.getsockname()[1]


def ws_daemon_argv(codex, port, concurrency=None) -> list[str]:
    """argv for a detached app-server listening on loopback ws `port` with the `concurrency` cap (None: the engine default)."""
    if concurrency is None:
        concurrency = _session_server().CONCURRENCY_DEFAULT
    return [codex, "app-server", "-c", concurrency, "--listen", f"ws://{WS_HOST}:{port}"]


def read_ws_port(port_file) -> int | None:
    """The port recorded in `port_file`, or None when absent or unparseable."""
    try:
        return int(Path(os.fspath(port_file)).read_text().strip())
    except (OSError, ValueError):
        return None


def package_record_file(port_file: str | os.PathLike[str]) -> Path:
    """The record beside `port_file` of the Codex packages the config named when its daemon started."""
    target = Path(os.fspath(port_file))
    # trap: the name must not match the `ws-port*` glob, which would reap it as a dead port file
    return target.with_name(f"codex-packages.{target.name}")


def _reusable(port_file: str | os.PathLike[str], port: int, packages: frozenset[str]) -> bool:
    """True when the daemon on `port` may serve a config naming `packages`: it names none, or the daemon started under the same ones."""
    if not packages:
        return True
    try:
        recorded = package_record_file(port_file).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return False
    return recorded[:1] == [str(port)] and frozenset(recorded[1:]) == packages


def _record_packages(port_file: str | os.PathLike[str], port: int, packages: frozenset[str]) -> None:
    record = package_record_file(port_file)
    try:
        if packages:
            record.write_text("\n".join([str(port), *sorted(packages)]), encoding="utf-8")
        else:
            record.unlink(missing_ok=True)
    except OSError as exc:
        print(f"unimatrix-codex-launch: daemon package record not written ({exc})", file=sys.stderr)


def reap_dead_port_files(port_dir: Path, keep: Path, live: Callable[[int], bool] = ws_live) -> None:
    """Remove every `ws-port*` record in `port_dir` (the retired shared `ws-port` included) except `keep` whose recorded daemon is not live."""
    for f in port_dir.glob("ws-port*"):
        if f == keep or f.name.endswith(".lock"):
            continue
        port = read_ws_port(f)
        if port is None or not live(port):
            f.unlink(missing_ok=True)
            package_record_file(f).unlink(missing_ok=True)


def _take_lock(lock, stale_seconds) -> bool:
    """True when this call created `lock`; a lock older than `stale_seconds` is removed first."""
    try:
        if time.time() - lock.stat().st_mtime > stale_seconds:
            lock.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        return True
    except FileExistsError:
        return False


def ensure_ws_daemon(codex: str, port_file: str | os.PathLike[str], popen: Callable[..., object] = subprocess.Popen,
                     live: Callable[[int], bool] = ws_live, sleep: Callable[[float], object] = time.sleep,
                     ready_seconds: float = READY_SECONDS, concurrency: str | None = None,
                     alloc: Callable[[], int] = free_loopback_port, env: Mapping[str, str] | None = None,
                     cwd: str | os.PathLike[str] | None = None,
                     packages: frozenset[str] = frozenset()) -> tuple[int, bool]:
    """(port, started): reuse the daemon recorded in `port_file` when it is live, else start one on a fresh port.

    A live daemon is reused only if it started while the config named `packages`, the Codex packages it names now
    (any live daemon when it names none); a replaced daemon is left running.
    A started daemon runs in `cwd`, the directory every thread it serves records.
    A lock file beside `port_file` serializes starters, so concurrent first launches share one daemon.
    A daemon already live keeps the cap it started with; `concurrency` applies only to a daemon this call starts.
    The daemon env never carries the expected-model variable: the daemon outlives the launch that started it.
    Raises RuntimeError if a started daemon is not accepting in time, or the lock is not released in time."""
    target = Path(os.fspath(port_file))
    lock = target.with_name(target.name + ".lock")
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + ready_seconds * 2
    while not _take_lock(lock, ready_seconds * 2 + 5):
        port = read_ws_port(target)
        if port is not None and live(port) and _reusable(target, port, packages):
            return port, False
        if time.monotonic() >= deadline:
            raise RuntimeError(f"another launch holds {lock} and no daemon came up")
        sleep(0.25)
    try:
        port = read_ws_port(target)
        if port is not None and live(port) and _reusable(target, port, packages):
            return port, False
        reap_dead_port_files(target.parent, target, live)
        port = alloc()
        # trap: DETACHED_PROCESS cancels CREATE_NO_WINDOW, so each process the daemon starts opens a visible console.
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        daemon_env = {k: v for k, v in (os.environ if env is None else env).items() if k != EXPECTED_MODEL_ENV}
        popen(ws_daemon_argv(codex, port, concurrency), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, env=daemon_env, cwd=cwd, **({"creationflags": flags} if flags else {}))
        ready = time.monotonic() + ready_seconds
        while time.monotonic() < ready:
            if live(port):
                # record first: a launch waiting on the lock must not see the new port without it
                _record_packages(target, port, packages)
                target.write_text(str(port))
                return port, True
            sleep(0.25)
        raise RuntimeError(f"app-server not accepting on ws://{WS_HOST}:{port} after {ready_seconds}s")
    finally:
        lock.unlink(missing_ok=True)


def ws_tui_argv(codex, port, args) -> list[str]:
    """The attached-TUI command line: --remote ws://127.0.0.1:<port> then the caller's args."""
    return [codex, "--remote", f"ws://{WS_HOST}:{port}", *args]


def tui_argv(codex, sock, args):
    """The attached-TUI command line: --remote unix://<sock> then the caller's args."""
    return [codex, "--remote", f"unix://{sock}", *args]


_VALUE_OPTIONS = frozenset({
    "-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env",
    "-i", "--image", "--local-provider", "-p", "--profile", "-s", "--sandbox",
    "-C", "--cd", "--add-dir", "-a", "--ask-for-approval", "-m", "--model", "--env",
})

# external-constraint: codex 0.172 subcommands that do not start an interactive session (`codex --help`)
_NON_INTERACTIVE = frozenset({
    "agents", "exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server", "remote-control",
    "app", "completion", "update", "doctor", "sandbox", "debug", "apply", "a", "queue", "archive", "delete",
    "migrate-rollouts", "migrate-nfs-db", "unarchive", "cloud", "exec-server", "features", "help",
})
# external-constraint: codex 0.172 exits with an error for these when --remote is given
_REMOTE_REFUSED = frozenset({"--no-daemon", "--add-dir", "--oss", "--local-provider", "--worktree"})
_WRITABLE_ROOTS_KEY = "sandbox_workspace_write.writable_roots"
_ALWAYS_EMBEDDED = frozenset({"--help", "-h", "--version", "-V"})


def first_positional(args) -> str | None:
    """The first positional before `--`, skipping each option's value; None when there is none."""
    end = args.index("--") if "--" in args else len(args)
    i = 0
    while i < end:
        arg = args[i]
        if not arg.startswith("-") or arg == "-":
            return arg
        i += 2 if arg in _VALUE_OPTIONS else 1
    return None


def _config_keys(options, *, compact=False) -> list[str]:
    keys = []
    words = iter(options)
    for arg in words:
        if arg in ("-c", "--config"):
            value = next(words, "")
        elif arg.startswith("--config="):
            value = arg[len("--config="):]
        elif compact and arg.startswith("-c"):
            value = arg[2:].removeprefix("=")
        else:
            if arg in _VALUE_OPTIONS:
                next(words, None)
            continue
        keys.append(value.split("=", 1)[0].strip())
    return keys


def em_effort_options(args: list[str]) -> list[str]:
    """Return the legacy headless effort flags when the caller omitted effort."""
    end = args.index("--") if "--" in args else len(args)
    if EFFORT_KEY in _config_keys(args[:end], compact=True):
        return []
    return ["-c", 'model_reasoning_effort="medium"']


def _option_value(args: list[str], index: int, short: str, long: str) -> tuple[str, int]:
    option = args[index]
    if option in (short, long):
        return args[index + 1] if index + 1 < len(args) else "", 2
    if option.startswith(long + "="):
        return option[len(long) + 1:], 1
    if option.startswith(short) and not option.startswith("--"):
        return option[len(short):].removeprefix("="), 1
    return "", 0


def _effort_profile_source(source: str, effort: str) -> str:
    assignment = f'{EFFORT_KEY} = "{effort}"\n'
    parsed = tomllib.loads(source)
    if EFFORT_KEY not in parsed:
        return assignment + source
    parsed[EFFORT_KEY] = effort
    # Validate the splice against the whole document, including tables and multiline strings.
    key = rf"""(?m)^[ \t]*(?:{EFFORT_KEY}|"{EFFORT_KEY}"|'{EFFORT_KEY}')[ \t]*="""
    for match in re.finditer(key, source):
        for newline in re.finditer(r"\n|\Z", source[match.end():]):
            end = match.end() + newline.end()
            candidate = source[:match.start()] + assignment + source[end:]
            try:
                if tomllib.loads(candidate) == parsed:
                    return candidate
            except tomllib.TOMLDecodeError:
                continue
    raise ValueError(f"cannot replace {EFFORT_KEY} in caller profile")


def _names_model_option(options) -> bool:
    """True when the caller's options choose a model."""
    return "model" in _config_keys(options, compact=True) or any(
        arg == "--model" or arg.startswith("--model=") or (arg.startswith("-m") and not arg.startswith("--"))
        for arg in options)


def _recorded_model(args, home) -> str | None:
    """The model the session `resume` names by id last ran on, or None when that is not established."""
    options = args[:args.index("--")] if "--" in args else args
    positionals = []
    words = iter(options)
    for arg in words:
        if arg in _VALUE_OPTIONS:
            next(words, None)
        elif not arg.startswith("-"):
            positionals.append(arg)
    if "--last" in options or len(positionals) < 2 or not _SESSION_ID.fullmatch(positionals[1]):
        return None
    try:
        path = load_sibling("unimatrix-peer-codex").rollout_path(positionals[1], home)
        if path is None:
            return None
        # Not splitlines(): JSON strings may hold raw U+2028, which it would break a row on.
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    for line in reversed(lines):
        if '"turn_context"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("type") == "turn_context":
            payload = row.get("payload")
            model = payload.get("model") if isinstance(payload, dict) else None
            return model if isinstance(model, str) and model else None
    return None


def _resume_without_effort(args, why) -> list[str]:
    """A resume's args minus the caller's effort; says so on stderr when there was one to drop."""
    end = args.index("--") if "--" in args else len(args)
    options = args[:end]
    kept = []
    i = 0
    while i < end:
        value, consumed = _option_value(options, i, "-c", "--config")
        if consumed and value.partition("=")[0].strip() == EFFORT_KEY:
            i += consumed
            continue
        consumed = consumed or (2 if options[i] in _VALUE_OPTIONS else 1)
        kept.extend(options[i:i + consumed])
        i += consumed
    if len(kept) != len(options):
        print(f"unimatrix-codex-launch: reasoning effort not applied to this resume ({why}); "
              "resuming without it", file=sys.stderr)
    return [*kept, *args[end:]]


@contextmanager
def _interactive_effort_profile(args: list[str]) -> Iterator[list[str]]:
    """Yield runtime-client args with a private effort profile, cleaned up after the client exits.

    A resume gets a profile only for an explicit effort, and it then names the model to keep."""
    end = args.index("--") if "--" in args else len(args)
    options = args[:end]
    if first_positional(args) in _NON_INTERACTIVE or _ALWAYS_EMBEDDED.intersection(options):
        yield args
        return
    effort = None
    profile = None
    profile_span = (0, 0)
    forwarded = []
    i = 0
    while i < len(options):
        value, consumed = _option_value(options, i, "-c", "--config")
        if consumed:
            key, _, raw = value.partition("=")
            if key.strip() == EFFORT_KEY:
                try:
                    selected = tomllib.loads(f"value = {raw}")["value"]
                except tomllib.TOMLDecodeError:
                    selected = raw
                if not isinstance(selected, str) or selected not in _EFFORT_VALUES:
                    yield args
                    return
                effort = selected
            else:
                forwarded.extend(options[i:i + consumed])
        else:
            value, consumed = _option_value(options, i, "-p", "--profile")
            if consumed:
                if profile is not None or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
                    yield args
                    return
                profile = value
                profile_span = (len(forwarded), len(forwarded) + consumed)
            else:
                consumed = 2 if options[i] in _VALUE_OPTIONS else 1
            forwarded.extend(options[i:i + consumed])
        i += consumed
    resume = is_resume(args)
    if resume and effort is None:
        yield args
        return
    configured_home = os.environ.get("CODEX_HOME")
    home = Path(configured_home) if configured_home else Path.home() / ".codex"
    if configured_home and not home.is_dir():
        if resume:
            yield _resume_without_effort(args, "CODEX_HOME is not a directory")
        else:
            yield [*em_effort_options(args), *args]
        return
    source = ""
    caller_settings = {}
    if profile is not None:
        try:
            source = (home / f"{profile}.config.toml").read_text(encoding="utf-8")
            caller_settings = tomllib.loads(source)
        except (OSError, ValueError):
            # Let the native client diagnose an unreadable or invalid caller profile.
            yield args
            return
        if effort is None and EFFORT_KEY in caller_settings:
            yield args
            return
    model = None
    if resume and "model" not in caller_settings and not _names_model_option(options):
        model = _recorded_model(args, home)
        if model is None:
            yield _resume_without_effort(args, "the session's recorded model is not established")
            return
    content = _effort_profile_source(source, effort or "medium")
    if model is not None:
        content = f"model = {json.dumps(model, ensure_ascii=False)}\n{content}"
    home.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".unimatrix-effort-", dir=home) as staging:
        name = Path(staging).name.removeprefix(".")
        filename = f"{name}.config.toml"
        staged = Path(staging) / filename
        target = home / filename
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="utf-8") as stream:
            stream.write(content)
        # Link only after the file is complete, and never replace an existing profile.
        os.link(staged, target)
        try:
            del forwarded[profile_span[0]:profile_span[1]]
            yield ["--profile", name, *forwarded, *args[end:]]
        finally:
            if target.exists() and os.path.samestat(staged.stat(), target.stat()):
                target.unlink()


def embedded_reason(args) -> str | None:
    """None when args can attach to a private server; "" for a silent embedded launch; else the stderr notice."""
    end = args.index("--") if "--" in args else len(args)
    options = args[:end]
    if any(arg in _ALWAYS_EMBEDDED for arg in options) or first_positional(args) in _NON_INTERACTIVE:
        return ""
    for arg in options:
        name = arg.split("=", 1)[0]
        if name in _REMOTE_REFUSED:
            return f"codex refuses {name} with --remote"
    if _WRITABLE_ROOTS_KEY in _config_keys(options):
        return f"codex refuses {_WRITABLE_ROOTS_KEY} overrides with --remote"
    return None


def interactive_terminal() -> bool:
    """True when stdin and stdout are both terminals."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (ValueError, AttributeError, OSError):
        return False


def is_resume(args) -> bool:
    """True when the first positional is `resume`: the launch reopens a stored thread."""
    return first_positional(args) == "resume"


def select_model(args) -> tuple[list[str], str | None]:
    """Select the codex em-role model (Sol) for standard EM launches; explicit native model overrides remain caller-owned.

    external-constraint: `resume` gets no model and no expectation; codex exits on an override when resuming."""
    if is_resume(args):
        return args, None
    option_end = args.index("--") if "--" in args else len(args)
    for i, arg in enumerate(args[:option_end]):
        if arg == "--model" or arg.startswith("--model=") or (arg.startswith("-m") and not arg.startswith("--")):
            return args, None
        if arg in ("-c", "--config") and i + 1 < len(args):
            if args[i + 1].split("=", 1)[0].strip() == "model":
                return args, None
        if arg.startswith("--config=") and arg[len("--config="):].split("=", 1)[0].strip() == "model":
            return args, None
    from coordinator_core.agent_pipe.model_tiers import LAUNCH_TIERS, resolve

    model = resolve("codex", LAUNCH_TIERS["em"])[1]
    insert_at = 0
    while insert_at < option_end and args[insert_at].startswith("-"):
        insert_at += 2 if args[insert_at] in _VALUE_OPTIONS else 1
    insert_at = min(insert_at, option_end)
    return [*args[:insert_at], "--model", model, *args[insert_at:]], model


def redirected_streams() -> dict[str, object]:
    """Standard streams that are redirected to a real handle, keyed for subprocess; the rest are inherited."""
    streams = {}
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            if stream is not None and not stream.isatty():
                stream.fileno()
                streams[name] = stream
        except (ValueError, OSError, AttributeError):
            continue
    return streams


def _windowsapps_heal() -> "ModuleType":
    return importlib.import_module("coordinator_core.install.codex_windowsapps_heal")


def _heal_windowsapps() -> None:
    """Repair config paths a Codex app update deleted; never blocks the launch."""
    try:
        heal = _windowsapps_heal()
        for note in heal.heal(install_location_resolver=heal.resolve_install_location).notes:
            print(f"unimatrix-codex-launch: {note}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 -- fail open
        print(f"unimatrix-codex-launch: WindowsApps path heal skipped ({exc})", file=sys.stderr)


def _config_packages() -> frozenset[str]:
    """The Codex packages the config names now; empty (reuse as usual) when that cannot be read."""
    try:
        heal = _windowsapps_heal()
        return heal.referenced_packages(heal.codex_root(None, os.environ, None))
    except Exception as exc:  # noqa: BLE001 -- fail open
        print(f"unimatrix-codex-launch: Codex package check skipped ({exc})", file=sys.stderr)
        return frozenset()


def _windows_launch(codex: str, args: list[str], session_server: ModuleType) -> int:
    from coordinator_core.codex_runner.codex_spawn_env import place_installed_pwsh

    served_args, requested_cap = split_concurrency(args)
    cap = requested_cap or session_server.CONCURRENCY_DEFAULT
    env = place_installed_pwsh(dict(os.environ), os.environ, windows=True)
    options = args[:args.index("--")] if "--" in args else args
    if any(arg == "--remote" or arg.startswith("--remote=") for arg in options):
        return subprocess.call([codex, *args], env=env, creationflags=0, **redirected_streams())  # popup-intentional-last-resort: codex shares the invoking console
    cmd = [codex, "-c", cap, *served_args]
    reason = embedded_reason(args)
    if reason is None and interactive_terminal():
        try:
            pc = load_sibling("unimatrix-peer-codex")
            launch_cwd = os.getcwd()
            port, started = ensure_ws_daemon(codex, ws_port_file(pc.codex_home(), launch_cwd),
                                             concurrency=cap, env=env, cwd=launch_cwd,
                                             packages=_config_packages())
            if requested_cap and not started:
                print(f"unimatrix-codex-launch: this directory's daemon already live; requested {requested_cap} "
                      "not applied (it keeps the cap it started with)", file=sys.stderr)
            cmd = ws_tui_argv(codex, port, served_args)
        except (RuntimeError, OSError) as exc:
            reason = f"{exc}"
    if reason:
        print(f"unimatrix-codex-launch: {reason}; starting codex without --remote", file=sys.stderr)
    return subprocess.call(cmd, env=env, creationflags=0, **redirected_streams())  # popup-intentional-last-resort: codex shares the invoking console


def main(argv: Sequence[str] | None = None) -> int:
    session_server = _session_server()
    for name in (session_server.SOCK_ENV, session_server.HOST_PID_ENV):
        os.environ.pop(name, None)
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--help"], ["-h"]):
        print(__doc__)
        return 0
    codex = shutil.which("codex")
    if not codex:
        print("unimatrix-codex-launch: codex is not on PATH", file=sys.stderr)
        return 127
    args, expected = select_model(args)
    if expected:
        os.environ[EXPECTED_MODEL_ENV] = expected
        print(f"unimatrix-codex-launch: requested {expected}; native SessionStart verifies startup. "
              "If unavailable, run `codex login` and retry; no fallback model is selected.", file=sys.stderr)
    else:
        os.environ.pop(EXPECTED_MODEL_ENV, None)
    positional = first_positional(args)
    if os.name == "nt":
        sys.path.insert(0, str(HERE.parents[1]))
        # before anything reads the config: a hook runs too late, Codex loads MCP servers first
        _heal_windowsapps()
        if positional in {"exec", "e", "review"}:
            args = [*em_effort_options(args), *args]
        with ExitStack() as stack:
            try:
                client_args = stack.enter_context(_interactive_effort_profile(args))
            except (OSError, ValueError):
                if is_resume(args):
                    client_args = _resume_without_effort(args, "the private profile could not be written")
                else:
                    client_args = [*em_effort_options(args), *args]
            return _windows_launch(codex, client_args, session_server)
    # POSIX replaces the host PID with Codex for private-server registration and lifetime.
    if positional not in _NON_INTERACTIVE - {"exec", "e", "review"}:
        args = [*em_effort_options(args), *args]
    served_args, requested_cap = split_concurrency(args)
    cap = requested_cap or session_server.CONCURRENCY_DEFAULT
    options = args[:args.index("--")] if "--" in args else args
    if any(arg == "--remote" or arg.startswith("--remote=") for arg in options):
        os.execv(codex, [codex, *args])
        return 0
    embedded = [codex, "-c", cap, *served_args]
    if expected or is_resume(args):
        cmd = embedded
        reason = embedded_reason(args)
        if reason is None and interactive_terminal():
            try:
                sock = session_server.start(codex, os.getpid(), dict(os.environ), READY_SECONDS, concurrency=cap)
                cmd = tui_argv(codex, sock, served_args)
            except (RuntimeError, OSError) as exc:
                reason = f"private app-server unavailable: {exc}"
        if reason:
            print(f"unimatrix-codex-launch: {reason}; starting codex embedded "
                  "(session name and roster row wait for the first prompt)", file=sys.stderr)
        os.execv(codex, cmd)
        return 0
    pc = load_sibling("unimatrix-peer-codex")
    sock = pc.socket_path()
    default_sock = str(pc.codex_home() / pc.CONTROL_SOCKET)
    try:
        started = ensure_daemon(codex, sock, default_sock, concurrency=cap)
        if requested_cap and not started:
            print(f"unimatrix-codex-launch: shared daemon already live; requested {requested_cap} not applied "
                  "(it keeps the cap it started with)", file=sys.stderr)
    except (RuntimeError, OSError) as exc:
        print(f"unimatrix-codex-launch: {exc}; starting codex without --remote "
              "(peer messages still arrive through the queue)", file=sys.stderr)
        cmd = embedded
    else:
        cmd = tui_argv(codex, sock, served_args)
    os.execv(cmd[0], cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
