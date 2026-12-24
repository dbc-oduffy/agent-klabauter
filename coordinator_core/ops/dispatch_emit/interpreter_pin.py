"""Resolve the interpreter a target repo's targeted tests must run under, and render the prompt clause.

A `targeted_test_launcher:` key outranks the interpreter ladder: a repo-relative launcher script plus
the repo's own fixed args, run as `python <value> <test paths>`. The launcher re-execs under the
repo's pinned interpreter, so committed config never carries a host path; the engine adds no flag.

Ladder, first hit wins: `targeted_test_python:` in the repo's coordinator.local.md, then an explicit
interpreter leading `fast_test_cmd:` (absolute path or versioned name; bare python/python3 is not a
pin, and only when it runs `-m <module>`: an interpreter plus a script is a wrapper's launcher, not a pin),
then, for the agent-klabauter root only, the provisioned interpreter (one in-process pin read per process,
lazy), then none. `targeted_test_python: machine-local:<key>` resolves the key through the per-box registry, so tracked config
carries no host path. A pin is one executable: arguments or spaces resolve as "not on PATH". Pin
resolution is in-process: shutil.which and os.access.
"""
from __future__ import annotations

import functools
from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import NamedTuple, Optional, Union

from coordinator_core.resolve_validation_cmd import read_local_md_key

PORTABLE_CLAUSE = "Run Python as `python3`, falling back to `python` when `python3` is absent."
DEFECT_PREFIX = "interpreter-resolution-defect:"


def literal_paths_clause() -> str:
    """The literal-path and file-cap rule for a test command; the cap is the suite guard's own, read at call time."""
    from coordinator_core.ops.review_mint.execute_review import guard_file_cap

    cap = guard_file_cap()
    return (
        "Name every test path literally in the command (`pytest tests/a.py tests/b.py`), "
        "never through a shell variable such as `FILES=...; pytest $FILES`: the suite guard denies it. "
        f"A command names at most {cap} test files; more files run as successive commands of at most {cap} "
        "each, and the result sums tests_run and tests_failed over every command."
    )


def __getattr__(name: str) -> str:
    if name == "LITERAL_PATHS_CLAUSE":
        return literal_paths_clause()
    raise AttributeError(name)

_VERSIONED_NAME = re.compile(r"^python\d+\.\d+(\.exe)?$", re.IGNORECASE)
_ABS_INTERPRETER = re.compile(r"^python[\d.]*(\.exe)?$", re.IGNORECASE)

LAUNCHER_KEY = "targeted_test_launcher"
SOURCE_KEY = "targeted_test_python"
MACHINE_LOCAL_PREFIX = "machine-local:"
REMEDY = (
    "declare `targeted_test_python: machine-local:<key>` in coordinator.local.md "
    "(set <key> to a Python that imports the repo's packages on each box)"
)
CONFIG_FILE = "coordinator.local.md"
SOURCE_FAST_CMD = "fast_test_cmd"
SOURCE_PROVISIONED = "provisioned"
SOURCE_NONE = "none"
SOURCE_PATH = "path-unpinned"


class TargetedPython(NamedTuple):
    """`command` is the pin as declared (None when no pin); `defect` is set when a declared pin does not resolve."""

    command: Optional[str]
    source: str
    defect: Optional[str]


def config_path(repo_root: Union[str, Path]) -> str:
    """Absolute path of the file `repo_root`'s pin is read from (the file need not exist yet)."""
    return str(Path(os.path.abspath(str(repo_root))) / CONFIG_FILE)


def remedy_for(repo_root: Union[str, Path]) -> str:
    """`REMEDY` naming the absolute config file to edit for `repo_root`; every printer of the remedy uses this."""
    return f"{REMEDY}; config file: {config_path(repo_root)}"


def _leading_interpreter(fast_test_cmd: str) -> Optional[str]:
    """The first token of `fast_test_cmd` when it is an explicit interpreter, else None."""
    try:
        tokens = shlex.split(fast_test_cmd, posix=os.name != "nt")
    except ValueError:
        tokens = fast_test_cmd.split()
    if not tokens:
        return None
    token = tokens[0].strip("\"'")
    if _is_absolute(token):
        base = re.split(r"[\\/]", token)[-1]
        named = bool(_ABS_INTERPRETER.match(base))
    else:
        named = bool(_VERSIONED_NAME.match(token))
    if not named or not _runs_module_or_alone(tokens[1:]):
        return None
    return token


def _runs_module_or_alone(rest: list) -> bool:
    """True when the interpreter's arguments are flags then `-m <module>` (or nothing): a script or a
    flag-argument pair is a wrapper's launcher, not the test interpreter."""
    for tok in rest:
        if tok == "-m":
            return True
        if not tok.startswith("-"):
            return False
    return not rest


def _is_absolute(token: str) -> bool:
    return os.path.isabs(token) or bool(re.match(r"^[A-Za-z]:[\\/]", token))


def _unresolved(command: str) -> Optional[str]:
    """None when `command` resolves on this host; else the reason it does not."""
    if _is_absolute(command):
        if os.path.isfile(command):
            # X_OK degrades to F_OK on Windows; the exec bit is checked only where it exists.
            if os.name != "nt":
                if os.access(command, os.X_OK):
                    return None
            else:
                return None
        return f"{command} is not an executable file on this host"
    if shutil.which(command):
        return None
    return f"{command} is not on PATH on this host"


def _machine_local_pin(ref: str) -> TargetedPython:
    """`machine-local:<key>` resolved through the in-process registry; `command` is the box's interpreter, or
    the reference itself when the key is absent or its value does not resolve (the defect names the key)."""
    from coordinator_core.machine_resolver import registry_get

    key = ref[len(MACHINE_LOCAL_PREFIX):].strip()
    value = (registry_get(key) if key else None) or ""
    value = value.strip()
    if not value:
        return TargetedPython(ref, SOURCE_KEY, f"machine-local key `{key}` is not set on this host")
    defect = _unresolved(value)
    if defect:
        return TargetedPython(ref, SOURCE_KEY, f"machine-local key `{key}`: {defect}")
    return TargetedPython(value, SOURCE_KEY, None)


def resolve_targeted_test_python(repo_root: Union[str, Path]) -> TargetedPython:
    """The repo-pinned interpreter for targeted tests, per the module ladder."""
    root = str(repo_root)
    pin = read_local_md_key(root, SOURCE_KEY).strip()
    source = SOURCE_KEY
    if pin.lower().startswith(MACHINE_LOCAL_PREFIX):
        return _machine_local_pin(pin)
    if not pin:
        pin = _leading_interpreter(read_local_md_key(root, SOURCE_FAST_CMD)) or ""
        source = SOURCE_FAST_CMD
    if not pin:
        provisioned = _provisioned_for(root)
        if provisioned:
            return TargetedPython(provisioned, SOURCE_PROVISIONED, None)
        return TargetedPython(None, SOURCE_NONE, None)
    return TargetedPython(pin, source, _unresolved(pin))


@functools.lru_cache(maxsize=1)
def _provisioned_path() -> Optional[str]:
    """The provisioned interpreter, resolved once per process (the pin is read once)."""
    from coordinator_core.install.provisioned_interpreter import resolve_provisioned_interpreter

    return resolve_provisioned_interpreter().path


def _provisioned_for(root: str) -> Optional[str]:
    """The provisioned interpreter when ``root`` is the agent-klabauter root, else None; lazy so hook paths never reach it."""
    from coordinator_core.install.provisioned_interpreter import _AGENT_KLABAUTER_ROOT

    try:
        if Path(root).resolve() != _AGENT_KLABAUTER_ROOT:
            return None
    except OSError:
        return None
    return _provisioned_path()


def _launcher_clause(repo_root: Union[str, Path]) -> Optional[str]:
    """The launcher sentence when `targeted_test_launcher:` is declared, else None."""
    value = read_local_md_key(str(repo_root), LAUNCHER_KEY).strip()
    if not value:
        return None
    script = value.split()[0]
    if _is_absolute(script) or ".." in re.split(r"[\\/]", script):
        reason = f"{script} is not a repo-relative path"
    elif not (Path(repo_root) / script).is_file():
        reason = f"{script} does not exist in this repo"
    else:
        return (
            f"Run targeted tests as `python {value} <test paths>` (this repo's launcher, from "
            f"{LAUNCHER_KEY}), never bare pytest or another interpreter."
        )
    return (
        f"This repo declares `{LAUNCHER_KEY}: {value}` but it does not resolve: {reason}. "
        "Run no tests. Report status: error, tests_run: 0 and a summary starting "
        f"`{DEFECT_PREFIX}`. That is a resolution defect, not a test failure."
    )


def _prompt_python(repo_root: Union[str, Path]) -> TargetedPython:
    pinned = resolve_targeted_test_python(repo_root)
    if pinned.command is None and is_foreign(repo_root):
        pyproject = Path(repo_root) / "pyproject.toml"
        if pyproject.is_file() and _declared_pyproject_deps(pyproject):
            return _unpinned_foreign(repo_root) or pinned
    return pinned


def short_interpreter_clause(repo_root: Union[str, Path, None]) -> str:
    """Compact pinned-interpreter sentence for non-test-runner legs (falsifier/plan); empty when unpinned."""
    if repo_root is None:
        return ""
    pinned = _prompt_python(repo_root)
    if pinned.command and pinned.defect is None:
        return f" Run Python as `{pinned.command}`, never bare `python3` or `python`."
    return ""


def interpreter_clause(repo_root: Union[str, Path, None]) -> str:
    """The prompt sentence naming the interpreter; the portable python3/python text when nothing is pinned.

    A clause that lets tests run also carries `LITERAL_PATHS_CLAUSE`; a resolution defect runs none."""
    literal = literal_paths_clause()
    if repo_root is None:
        return f"{PORTABLE_CLAUSE} {literal}"
    launcher = _launcher_clause(repo_root)
    if launcher is not None:
        return launcher if DEFECT_PREFIX in launcher else f"{launcher} {literal}"
    pinned = _prompt_python(repo_root)
    if pinned.command is None:
        return f"{PORTABLE_CLAUSE} {literal}"
    if pinned.defect is None:
        return (
            f"Run Python as `{pinned.command}` (this repo's pinned interpreter, from {pinned.source}), "
            f"never bare `python3` or `python`. {literal}"
        )
    return (
        f"This repo pins `{pinned.command}` (from {pinned.source}) but it does not resolve: {pinned.defect}. "
        "Run no tests. Report status: error, tests_run: 0 and a summary starting "
        f"`{DEFECT_PREFIX}`. That is a resolution defect, not a test failure."
    )


# --- pytest capability of the chosen runner -------------------------------------------------------------
# A resolved pin proves the file exists, not that it can run the suite: a pin (or `sys.executable`) that
# lacks pytest ends a leg as "ran zero tests". Only confirmed imports are reused, by interpreter
# and import environment. A classifier is never a pin.
_PROBE_TIMEOUT_S = 5
_CAPABILITY_FILE = "pytest-capable-interpreters.json"
NO_PYTEST_REMEDY = "install pytest there (`<python> -m pip install pytest`) or point `targeted_test_python` at an interpreter that has it"


def _capability_cache_path() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "cache" / _CAPABILITY_FILE


def _identity(command: str) -> Optional[str]:
    try:
        real = os.path.realpath(command)
        st = os.stat(real)
    except OSError:
        return None
    return f"{real}|{st.st_mtime_ns}|{st.st_size}"


_VER_MARKER_VARS = frozenset({"python_version", "python_full_version", "implementation_version"})
_PY_MARKER_VARS = _VER_MARKER_VARS | frozenset({"implementation_name", "platform_python_implementation"})
_DIST_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")

_DIST_PROBE_SCRIPT = (
    "import ast, importlib.metadata as m, json, os, platform as p, sys\n"
    "env = {'os_name': os.name, 'sys_platform': sys.platform, "
    "'platform_python_implementation': p.python_implementation(), "
    "'python_version': f'{sys.version_info[0]}.{sys.version_info[1]}', "
    "'python_full_version': p.python_version(), 'implementation_name': sys.implementation.name, "
    "'implementation_version': f'{sys.implementation.version[0]}.{sys.implementation.version[1]}.{sys.implementation.version[2]}', "
    "'extra': ''}\n"
    "env.update(json.loads(sys.argv[1]))\n"
    "ver = {'python_version', 'python_full_version', 'implementation_version'}\n"
    "tv = lambda s: tuple(int(x) for x in str(s).split('.') if x.isdigit())\n"
    "def val(n):\n"
    "    if isinstance(n, ast.Constant) and isinstance(n.value, str): return n.value\n"
    "    if isinstance(n, ast.Name) and n.id in env: return env[n.id]\n"
    "    raise ValueError\n"
    "def ev(n):\n"
    "    if isinstance(n, ast.Expression): return ev(n.body)\n"
    "    if isinstance(n, ast.BoolOp):\n"
    "        vs = [ev(x) for x in n.values]\n"
    "        return all(vs) if isinstance(n.op, ast.And) else any(vs)\n"
    "    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not): return not ev(n.operand)\n"
    "    if isinstance(n, ast.Compare) and len(n.ops) == 1 and len(n.comparators) == 1:\n"
    "        l, o, r = n.left, n.ops[0], n.comparators[0]\n"
    "        lv, rv = val(l), val(r)\n"
    "        if isinstance(o, ast.In): return lv in rv\n"
    "        if isinstance(o, ast.NotIn): return lv not in rv\n"
    "        iv = (isinstance(l, ast.Name) and l.id in ver) or (isinstance(r, ast.Name) and r.id in ver)\n"
    "        a, b = (tv(lv), tv(rv)) if iv else (lv, rv)\n"
    "        if isinstance(o, ast.Eq): return a == b\n"
    "        if isinstance(o, ast.NotEq): return a != b\n"
    "        if isinstance(o, ast.Lt): return a < b\n"
    "        if isinstance(o, ast.LtE): return a <= b\n"
    "        if isinstance(o, ast.Gt): return a > b\n"
    "        if isinstance(o, ast.GtE): return a >= b\n"
    "    raise ValueError\n"
    "for d, mk in json.loads(sys.argv[2]):\n"
    "    if mk:\n"
    "        try:\n"
    "            if not ev(ast.parse(mk, mode='eval')): continue\n"
    "        except Exception: continue\n"
    "    m.distribution(d)\n"
)


def _host_marker_env() -> dict[str, str]:
    import platform

    from coordinator_core import host_facts

    iv = sys.implementation.version
    return {
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform_machine": host_facts.machine(),
        "platform_python_implementation": platform.python_implementation(),
        "platform_release": host_facts.release(),
        "platform_system": host_facts.system(),
        "platform_version": host_facts.version(),
        "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}",
        "python_full_version": platform.python_version(),
        "implementation_name": sys.implementation.name,
        "implementation_version": f"{iv[0]}.{iv[1]}.{iv[2]}",
        "extra": "",
    }


def _eval_pep508_marker(marker: str, env: dict[str, str]) -> bool:
    import ast

    def _ver(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.split(".") if x.isdigit())

    def _val(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        raise ValueError(marker)

    def _ok(node: ast.AST) -> bool:
        if isinstance(node, ast.Expression):
            return _ok(node.body)
        if isinstance(node, ast.BoolOp):
            vals = [_ok(v) for v in node.values]
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not _ok(node.operand)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            lhs_node, op, rhs_node = node.left, node.ops[0], node.comparators[0]
            lhs, rhs = _val(lhs_node), _val(rhs_node)
            if isinstance(op, ast.In):
                return lhs in rhs
            if isinstance(op, ast.NotIn):
                return lhs not in rhs
            is_ver = (isinstance(lhs_node, ast.Name) and lhs_node.id in _VER_MARKER_VARS) or (
                isinstance(rhs_node, ast.Name) and rhs_node.id in _VER_MARKER_VARS
            )
            a, b = (_ver(lhs), _ver(rhs)) if is_ver else (lhs, rhs)
            if isinstance(op, ast.Eq):
                return a == b
            if isinstance(op, ast.NotEq):
                return a != b
            if isinstance(op, ast.Lt):
                return a < b
            if isinstance(op, ast.LtE):
                return a <= b
            if isinstance(op, ast.Gt):
                return a > b
            if isinstance(op, ast.GtE):
                return a >= b
        raise ValueError(marker)

    try:
        return _ok(ast.parse(marker, mode="eval"))
    except (SyntaxError, ValueError):
        return False


def _marker_uses_python_vars(marker: str) -> bool:
    import ast

    try:
        tree = ast.parse(marker, mode="eval")
    except SyntaxError:
        return False
    return any(isinstance(n, ast.Name) and n.id in _PY_MARKER_VARS for n in ast.walk(tree))


def _declared_pyproject_deps(pyproject: Path) -> tuple[tuple[str, str], ...]:
    """`(base_distribution_name, candidate_marker)` pairs from `[project].dependencies` in `pyproject.toml`."""
    import tomllib

    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    project = data.get("project") if isinstance(data, dict) else None
    raw_deps = project.get("dependencies") if isinstance(project, dict) else None
    if not isinstance(raw_deps, list):
        return ()
    env = _host_marker_env()
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_deps:
        if not isinstance(item, str):
            continue
        spec, sep, marker = item.partition(";")
        match = _DIST_NAME_RE.match(spec.strip())
        if not match:
            continue
        dist = match.group(0)
        cand_marker = ""
        if sep:
            marker = marker.strip()
            if marker:
                if _marker_uses_python_vars(marker):
                    cand_marker = marker
                elif not _eval_pep508_marker(marker, env):
                    continue
        key = (re.sub(r"[-_.]+", "-", dist).lower(), cand_marker)
        if key not in seen:
            seen.add(key)
            out.append((dist, cand_marker))
    return tuple(out)


def _in_process_distributions_ok(payload: str) -> bool:
    import importlib.metadata
    import json

    env = _host_marker_env()
    try:
        for dist, mk in json.loads(payload):
            if mk and not _eval_pep508_marker(mk, env):
                continue
            importlib.metadata.distribution(dist)
        return True
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return False


_LAUNCH = ContextVar("pytest_launch", default=None)
_PROBLEM = ContextVar("pytest_problem", default=None)


@contextmanager
def pytest_probe_environment(cwd, env_for, *, repo_root):
    """Use the test leg's working directory and apply the repo's gate env for each candidate."""
    prepared = functools.cache(env_for)
    persistent = Path(cwd).absolute() == Path(repo_root).absolute()
    token = _LAUNCH.set((str(cwd), prepared, persistent))
    try:
        yield prepared
    finally:
        _LAUNCH.reset(token)


def _probe_pytest(command: str, extra_args: tuple[str, ...] = ()) -> bool:
    launch = _LAUNCH.get()
    if launch is None and os.path.normcase(os.path.abspath(command)) == os.path.normcase(sys.executable):
        if not extra_args:
            import importlib.util

            return importlib.util.find_spec("pytest") is not None
        return _in_process_distributions_ok(extra_args[-1])
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    argv = [command, "-c", *extra_args] if extra_args else [command, "-c", "import pytest"]
    options = {"cwd": launch[0], "env": launch[1](command)} if launch else {}
    try:
        done = subprocess.run(argv, capture_output=True, timeout=_PROBE_TIMEOUT_S,
                              **options, **no_console_creationflags())
    except subprocess.TimeoutExpired:
        _PROBLEM.set(f"pytest capability unknown (probe timed out after {_PROBE_TIMEOUT_S}s)")
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        _PROBLEM.set(f"pytest capability unknown (probe failed to start: {exc})")
        return False
    if done.returncode == 0:
        return True
    if not extra_args:
        stderr = (done.stderr or b"").decode("utf-8", errors="replace").strip()
        if stderr and done.returncode == 1:
            _PROBLEM.set(f"it cannot import pytest: {stderr.splitlines()[-1]}")
        else:
            _PROBLEM.set(f"pytest capability unknown (probe exited {done.returncode})")
    return False


def _probe_distributions(command: str, deps: tuple[tuple[str, str], ...]) -> bool:
    import json

    env = _host_marker_env()
    host = {k: env[k] for k in ("platform_machine", "platform_release", "platform_system", "platform_version")}
    return _probe_pytest(command, (_DIST_PROBE_SCRIPT, json.dumps(host), json.dumps(deps)))


def _cache_bool(key: str, compute) -> bool:
    import json

    try:
        path: Optional[Path] = _capability_cache_path()
    except (OSError, ImportError, RuntimeError):
        path = None
    table: object = {}
    if path is not None:
        try:
            table = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            table = {}
    if isinstance(table, dict) and table.get(key) is True:
        return True
    ok = bool(compute())
    if ok and path is not None and isinstance(table, dict):
        table = {k: True for k, value in table.items() if value is True}
        table[key] = True
        if len(table) > 256:
            table = dict(list(table.items())[-256:])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(table), encoding="utf-8")
        except OSError:
            pass
    return ok


class _ProbeMiss(Exception):
    """An lru_cache stores return values, never exceptions."""


@functools.lru_cache(maxsize=64)
def _confirmed(key, command, deps, persistent):
    def probe():
        return _probe_pytest(command) if deps is None else _probe_distributions(command, deps)

    ok = _cache_bool(key, probe) if persistent else probe()
    if not ok:
        raise _ProbeMiss
    return True


def _capable(command, project="", deps=None):
    import hashlib
    import json

    launch = _LAUNCH.get()
    cwd, env = (launch[0], launch[1](command)) if launch else (os.getcwd(), os.environ)
    path = command if os.path.isabs(command) else shutil.which(command, path=env.get("PATH")) or command
    ident = _identity(path)
    if ident is None:
        _PROBLEM.set("pytest capability unknown (cannot stat interpreter)")
        return False
    # Include the invocation path for venv links. Never write environment values to disk.
    imports = {k: v for k, v in env.items() if k.startswith("PYTHON") or k in (
        "PATH", "HOME", "USERPROFILE", "APPDATA", "VIRTUAL_ENV", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
    )}
    scope = json.dumps([bool(launch), cwd, imports, project, deps], sort_keys=True).encode()
    key = f"{os.path.abspath(path)}|{ident}|{hashlib.sha256(scope).hexdigest()}"
    try:
        return _confirmed(key, command, deps, launch is None or launch[2])
    except _ProbeMiss:
        return False


def _imports_pytest(command: str) -> bool:
    _PROBLEM.set(None)
    return _capable(command)


def _has_declared_deps(command: str, pyproject_ident: str, deps: tuple[tuple[str, str], ...]) -> bool:
    return _capable(command, pyproject_ident, deps)


_imports_pytest.cache_clear = _has_declared_deps.cache_clear = _confirmed.cache_clear


def _fallback_candidates() -> list:
    """PATH's python3/python and `~/.local/bin`: the candidates after the pin and this process's own interpreter."""
    out: list = []
    for name in ("python3", "python"):
        for search in (None, str(Path.home() / ".local" / "bin")):
            hit = shutil.which(name, path=search)
            if hit:
                out.append(hit)
    return out


class InterpreterPinDefect(RuntimeError):
    """No interpreter may run a foreign repo's tests: its declared pin fails, or it declares none and no PATH Python
    imports pytest. `pin`, `source` and `defect` say why."""

    def __init__(self, repo_root: Union[str, Path], pin: TargetedPython) -> None:
        self.pin, self.source = pin.command, pin.source
        self.defect = pin.defect or f"no `{SOURCE_KEY}` pin is declared"
        what = f"pin `{pin.command}` (from {pin.source}): {self.defect}" if pin.command else self.defect
        super().__init__(f"interpreter-pin-defect: {what}; {remedy_for(repo_root)}")


def is_foreign(repo_root: Union[str, Path]) -> bool:
    """True when `repo_root` holds no `coordinator_core` package: the engine's own interpreter never runs its tests."""
    return not os.path.isdir(os.path.join(str(repo_root), "coordinator_core"))


def _path_python(name: str) -> Optional[str]:
    """`name` on PATH without the WindowsApps entries, whose Store alias is not an interpreter."""
    from coordinator_core.codex_runner.sandbox_preflight import is_windowsapps_path

    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return shutil.which(name, path=os.pathsep.join(e for e in entries if e and not is_windowsapps_path(e)))


def _leading_python(repo_root: Union[str, Path]) -> Optional[str]:
    """The interpreter leading the repo's `fast_test_cmd`: bare python/python3 from PATH, or a repo-relative path
    that exists (a venv's); None when it leads with neither."""
    tokens = read_local_md_key(str(repo_root), SOURCE_FAST_CMD).split()
    token = tokens[0].strip("\"'") if tokens else ""
    if token in ("python", "python3"):
        return _path_python(token)
    if not re.search(r"[\\/]", token) or not _ABS_INTERPRETER.match(re.split(r"[\\/]", token)[-1]):
        return None
    path = os.path.abspath(os.path.join(str(repo_root), token))
    return path if _unresolved(path) is None else None


_DEFAULT_PATH_PYTHON = _path_python


def _path_pythons(name: str) -> list[str]:
    """Every `name` on PATH across non-WindowsApps entries, in PATH order."""
    if _path_python is not _DEFAULT_PATH_PYTHON:
        hit = _path_python(name)
        return [hit] if hit else []
    from coordinator_core.codex_runner.sandbox_preflight import is_windowsapps_path

    out: list[str] = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not entry or is_windowsapps_path(entry):
            continue
        hit = shutil.which(name, path=entry)
        if hit:
            out.append(hit)
    return out


def _unpinned_candidates(repo_root: Union[str, Path]) -> list[str]:
    """All non-WindowsApps candidate interpreters for an unpinned foreign repo, deduped by realpath in order."""
    tokens = read_local_md_key(str(repo_root), SOURCE_FAST_CMD).split()
    token = tokens[0].strip("\"'") if tokens else ""
    raw: list[str] = []
    if token in ("python", "python3"):
        raw.extend(_path_pythons(token))
    else:
        lead = _leading_python(repo_root)
        if lead:
            raw.append(lead)
    raw.extend(_path_pythons("python3"))
    raw.extend(_path_pythons("python"))
    out: list[str] = []
    seen: set[str] = set()
    for cand in raw:
        try:
            key = os.path.normcase(os.path.realpath(cand))
        except OSError:
            key = os.path.normcase(cand)
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return out


def _unpinned_foreign(repo_root: Union[str, Path]) -> Optional[TargetedPython]:
    """The Python an unpinned foreign repo's tests run under, or None: candidates from its `fast_test_cmd` and all
    non-WindowsApps PATH entries (deduped by realpath) that import pytest, preferring the first with all `[project].dependencies`
    installed when `pyproject.toml` declares any, and falling back to the first pytest-capable candidate."""
    pyproject = Path(repo_root) / "pyproject.toml"
    deps = _declared_pyproject_deps(pyproject) if pyproject.is_file() else ()
    pyproj_ident = (_identity(str(pyproject)) or str(pyproject)) if deps else ""
    from coordinator_core.ops.dispatch_emit.repo_gate_env import RepoGateEnvRefused

    first_pytest: Optional[str] = None
    first_refusal = None
    for cand in _unpinned_candidates(repo_root):
        try:
            if not _imports_pytest(cand):
                continue
        except RepoGateEnvRefused as exc:
            if first_refusal is None:
                first_refusal = exc
            continue
        if first_pytest is None:
            first_pytest = cand
        if not deps or _has_declared_deps(cand, pyproj_ident, deps):
            return TargetedPython(cand, SOURCE_PATH, None)
    if first_pytest is None and first_refusal is not None:
        raise first_refusal
    return TargetedPython(first_pytest, SOURCE_PATH, None) if first_pytest else None


def resolve_test_runner_python(repo_root: Union[str, Path]) -> TargetedPython:
    """`resolve_targeted_test_python` whose command is also able to import pytest.

    For an engine root (`is_foreign` false) a pin that cannot is replaced, in order, by this process's interpreter
    and then the PATH ones, with source `pytest-fallback`; none importing pytest is a defect naming the pin, the
    probed set and the remedy. A foreign root's pin is never replaced: one that cannot import pytest is a defect
    at once, and no fallback is listed. An unpinned foreign root gets its own test command's Python or a PATH one
    (`_unpinned_foreign`). An unpinned engine root or an unresolved pin is returned as-is (the caller's own fallback
    and defect path apply)."""
    pin = resolve_targeted_test_python(repo_root)
    if pin.source == SOURCE_NONE and is_foreign(repo_root):
        _PROBLEM.set(None)
        candidate = _unpinned_foreign(repo_root)
        return candidate or pin._replace(defect=_PROBLEM.get())
    if not pin.command or pin.defect is not None or pin.source == SOURCE_NONE or _imports_pytest(pin.command):
        return pin
    problem = _PROBLEM.get() or "it cannot import pytest"
    remedy = "retry the probe" if problem.startswith("pytest capability unknown") else NO_PYTEST_REMEDY
    if is_foreign(repo_root):
        return TargetedPython(pin.command, pin.source, f"{problem} (tried {pin.command}); {remedy}")
    tried = [pin.command]
    seen = {os.path.normcase(os.path.realpath(pin.command))}
    for cand in [sys.executable, *_fallback_candidates()]:
        key = os.path.normcase(os.path.realpath(cand))
        if key in seen:
            continue
        seen.add(key)
        tried.append(cand)
        if _imports_pytest(cand):
            return TargetedPython(cand, "pytest-fallback", None)
    return TargetedPython(pin.command, pin.source, f"{problem} (tried {', '.join(tried)}); {remedy}")
