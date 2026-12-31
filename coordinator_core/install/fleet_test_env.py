"""coordinator_core.install.fleet_test_env -- does each registered fleet repo's test suite import?

`fleet_test_env_items` walks the repo registry and returns one `CheckItem` per worktree: a bounded
import probe (`pytest --collect-only` over the root conftest plus the first test module per
`testpaths` root, or an import of the declared test deps when no `testpaths` is set) that FAILs
naming the repo key and each missing module. With `install=True` each repo's declared dev/test
deps are pip-installed into its own `.venv` first.

Traps:
- Never pip-install into `engine_py`: another repo's dev pins would move the engine's own
  distributions. A repo without a `.venv` is collected under `engine_py` and a missing module FAILs.
- Never pass a pip override (`--break-system-packages`); a guarded interpreter's refusal is the FAIL.
- A probe that times out, a repo reached after the overall deadline and a registry root that did
  not answer are WARN "unmeasured", never FAIL; an unavailable interpreter stays FAIL.
- `FLEET_PROBE_PROCESS_BUDGET_S` is a child process-time budget (rusage delta), never a kill
  timeout; `FLEET_PROBE_KILL_CAP_S` is the wall-clock kill. Windows has no rusage: process time is
  reported unmeasured there and only the kill cap applies.
"""

from __future__ import annotations

import configparser
import fnmatch
import glob
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core.install.bounded_registry_path import touch_registry_path
from coordinator_core.install.setup_check import CheckItem
from coordinator_core.install.timeouts import FLEET_TEST_DEP_INSTALL_SECS
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.testing.nested_session_guard import guarded_child_env
from coordinator_core.win_portability import no_console_creationflags

FLEET_PROBE_PROCESS_BUDGET_S = 0.5
FLEET_PROBE_KILL_CAP_S = 20
FLEET_COLLECT_TOTAL_BUDGET_S = 240
FLEET_REPO_BUDGET_S = 120
_DETAIL_CAP = 99

_SCRATCH_DIRS = ("scratch", "scratchpad")
_VANISHED = re.compile(r"FileNotFoundError[^\n]*(?:" + "|".join(_SCRATCH_DIRS) + ")")
_NO_MODULE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
_COLLECTED = re.compile(r"(?:(\d+)/)?(\d+) tests? collected")
_NO_PYTEST = re.compile(r"No module named ['\"]?pytest['\"]?\s*$", re.MULTILINE)
_ERROR_LINE = re.compile(r"^(?:E\s+)?(\w*(?:Error|Exception)\b.*)$", re.MULTILINE)
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_TEST_MODULE_GLOBS = ("test_*.py", "*_test.py")
_SKIP_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", *_SCRATCH_DIRS})
_DEPS_PROBE_CODE = (
    "import importlib, importlib.metadata as m, sys\n"
    "bad = 0\n"
    "for n in sys.argv[1:]:\n"
    "    try:\n"
    "        m.version(n)\n"
    "        continue\n"
    "    except m.PackageNotFoundError:\n"
    "        pass\n"
    "    try:\n"
    "        importlib.import_module(n.replace('-', '_').replace('.', '_').lower())\n"
    "    except ImportError:\n"
    "        print(\"ModuleNotFoundError: No module named '%s'\" % n)\n"
    "        bad = 1\n"
    "sys.exit(bad)\n"
)


def _run(argv: list, cwd: Path, timeout: float) -> "subprocess.CompletedProcess":
    env = guarded_child_env(os.environ, cwd) if argv[1:3] == ["-m", "pytest"] else None
    return subprocess.run(
        argv,
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )


def _cap(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _DETAIL_CAP else text[: _DETAIL_CAP - 3] + "..."


def _read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}


def _ini_has_section(path: Path, section: str) -> bool:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return False
    return parser.has_section(section)


def _is_python_test_repo(root: Path) -> bool:
    """pytest's own config set, plus a root `conftest.py` for a repo relying on defaults."""
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        tool = _read_toml(pyproject).get("tool", {})
        if isinstance(tool, dict) and "ini_options" in (tool.get("pytest") or {}):
            return True
    if (root / "pytest.ini").is_file() or (root / "conftest.py").is_file():
        return True
    if (root / "tox.ini").is_file() and _ini_has_section(root / "tox.ini", "pytest"):
        return True
    return (root / "setup.cfg").is_file() and _ini_has_section(root / "setup.cfg", "tool:pytest")


def _requirement_lines(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in lines:
        spec = line.split(" #", 1)[0].strip()
        if spec and not spec.startswith(("#", "-")):
            out.append(spec)
    return out


def _declared_test_deps(root: Path) -> list:
    """Requirement specs a repo declares for testing: pyproject `test`/`dev` extras and dependency
    groups, then `requirements-dev.txt` / `requirements-test.txt`; de-duplicated, order kept."""
    specs: list = []
    data = _read_toml(root / "pyproject.toml")
    for table in (
        (data.get("project") or {}).get("optional-dependencies") or {},
        data.get("dependency-groups") or {},
    ):
        for group in ("test", "dev"):
            entries = table.get(group) if isinstance(table, dict) else None
            if isinstance(entries, list):
                specs.extend(e.strip() for e in entries if isinstance(e, str) and e.strip())
    for name in ("requirements-dev.txt", "requirements-test.txt"):
        specs.extend(_requirement_lines(root / name))
    return list(dict.fromkeys(specs))


def _venv_python(root: Path) -> Optional[Path]:
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def _tail(proc: "subprocess.CompletedProcess") -> str:
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else f"exit {proc.returncode}"


def _install_deps(key: str, py: Path, root: Path, deps: list, timeout: float) -> Optional[CheckItem]:
    """pip-installs `deps` into the interpreter `py`; a FAIL item on failure, None on success."""
    name = f"fleet-test-env:{key}"
    try:
        proc = _run([str(py), "-m", "pip", "install", *deps], root, timeout)
    except subprocess.TimeoutExpired:
        return CheckItem(name, True, f"unmeasured: dep install exceeded {int(timeout)}s", warn=True)
    except OSError as exc:
        return CheckItem(name, False, _cap(f"never ran: dep install: {exc}"))
    if proc.returncode != 0:
        return CheckItem(name, False, _cap(f"dep install failed: {_tail(proc)}"))
    return None


class _Prep(NamedTuple):
    """Per-root facts gathered under one registry-path bound."""

    python_repo: bool
    venv_py: Optional[Path]
    paths: list
    modules: int
    deps: list


def _testpaths(root: Path) -> list:
    """`testpaths` entries in pytest's own config precedence: pytest.ini, pyproject, tox.ini, setup.cfg."""
    found = _ini_testpaths(root / "pytest.ini", "pytest") or _toml_testpaths(root)
    return found or _ini_testpaths(root / "tox.ini", "pytest") or _ini_testpaths(root / "setup.cfg", "tool:pytest")


def _ini_testpaths(path: Path, section: str) -> list:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return []
    return parser.get(section, "testpaths", fallback="").split() if parser.has_section(section) else []


def _toml_testpaths(root: Path) -> list:
    tool = _read_toml(root / "pyproject.toml").get("tool", {})
    opts = (tool.get("pytest") or {}).get("ini_options") if isinstance(tool, dict) else None
    raw = opts.get("testpaths") if isinstance(opts, dict) else None
    if isinstance(raw, str):
        return raw.split()
    return [e for e in raw if isinstance(e, str)] if isinstance(raw, list) else []


def _first_test_module(directory: Path) -> Optional[Path]:
    """First test module under `directory` in sorted walk order; stops at the first hit."""
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            if any(fnmatch.fnmatch(fname, g) for g in _TEST_MODULE_GLOBS):
                return Path(dirpath) / fname
    return None


def _probe_paths(root: Path) -> tuple:
    """(argv paths, module count): the root conftest plus one test module per `testpaths` root."""
    paths: list = []
    if (root / "conftest.py").is_file():
        paths.append("conftest.py")
    modules = 0
    for entry in _testpaths(root):
        matches = sorted(glob.glob(str(root / entry))) if glob.has_magic(entry) else [str(root / entry)]
        for match in matches:
            target = Path(match)
            module = target if target.is_file() else (_first_test_module(target) if target.is_dir() else None)
            if module is None or module.suffix != ".py":
                continue
            try:
                rel = module.relative_to(root).as_posix()
            except ValueError:
                continue
            if rel not in paths:
                paths.append(rel)
                modules += 1
    return paths, modules


def _prepare(root: Path) -> _Prep:
    if not _is_python_test_repo(root):
        return _Prep(False, None, [], 0, [])
    paths, modules = _probe_paths(root)
    return _Prep(True, _venv_python(root), paths, modules, _declared_test_deps(root))


def _child_cpu_seconds() -> Optional[float]:
    """Cumulative CPU seconds of reaped child processes; `None` where the OS has no rusage."""
    try:
        import resource
    except ImportError:
        return None
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _dep_names(deps: list) -> list:
    names = []
    for spec in deps:
        match = _REQ_NAME.match(spec)
        if match:
            names.append(match.group(1))
    return list(dict.fromkeys(names))


def _process_time_note(before: Optional[float]) -> tuple:
    """(suffix, over_budget) for a probe that ran; the rusage delta is taken after the child exited."""
    after = _child_cpu_seconds()
    if before is None or after is None:
        return f" (process time unmeasured on {sys.platform})", False
    spent = after - before
    if spent > FLEET_PROBE_PROCESS_BUDGET_S:
        return f"; process time {int(spent * 1000)}ms over {int(FLEET_PROBE_PROCESS_BUDGET_S * 1000)}ms budget", True
    return "", False


def _probe(key: str, py: str, root: Path, prep: _Prep, timeout: float) -> CheckItem:
    name = f"fleet-test-env:{key}"
    deps_mode = prep.modules == 0
    if deps_mode:
        names = _dep_names(prep.deps)
        if not names:
            return CheckItem(name, True, "unmeasured: no testpaths module or declared test deps to probe", warn=True)
        argv = [py, "-c", _DEPS_PROBE_CODE, *names]
    else:
        argv = [py, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        for scratch in _SCRATCH_DIRS:
            argv.append(f"--ignore={scratch}")
        # A registered checkout can be nested inside a different fleet repository.
        argv.extend(["--confcutdir", str(root.resolve())])
        argv.extend(prep.paths)
    before = _child_cpu_seconds()
    try:
        proc = _run(argv, root, timeout)
    except subprocess.TimeoutExpired:
        return CheckItem(name, True, f"unmeasured: probe exceeded {int(timeout)}s", warn=True)
    except OSError as exc:
        return CheckItem(name, False, _cap(f"never ran: interpreter unavailable: {exc}"))
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0 and _VANISHED.search(output):
        return CheckItem(name, False, "never ran: a path vanished during collect")
    if proc.returncode == 0:
        note, over = _process_time_note(before)
        if deps_mode:
            return CheckItem(name, True, f"imported {len(names)} declared test deps{note}", warn=over)
        match = None
        for match in _COLLECTED.finditer(output):
            pass
        count = int(match.group(2)) if match else sum(1 for ln in output.splitlines() if "::" in ln)
        if count > 0:
            return CheckItem(name, True, f"collected {count}{note}", warn=over)
        return CheckItem(name, False, "collected 0 tests")
    if _NO_PYTEST.search(output):
        return CheckItem(name, True, f"advisory: pytest not installed in {py}; suite not collected", warn=True)
    modules = list(dict.fromkeys(_NO_MODULE.findall(output)))
    if modules:
        return CheckItem(name, False, _cap("missing: " + ", ".join(modules)))
    error = _ERROR_LINE.search(output)
    return CheckItem(name, False, _cap(error.group(1) if error else f"collect failed: {_tail(proc)}"))


def fleet_test_env_items(bin_dir: Path, engine_py: str, *, install: bool) -> list:
    """One CheckItem per registered fleet worktree: does its test suite import?

    Repos run sequentially under one `FLEET_COLLECT_TOTAL_BUDGET_S` deadline, each capped at
    `FLEET_REPO_BUDGET_S` for install plus probe; a repo reached after the deadline, a probe past
    `FLEET_PROBE_KILL_CAP_S` and a stalled registry root are WARN "unmeasured".
    `install=True` pip-installs declared deps into the repo's own `.venv` only.
    """
    from coordinator_core.install import git_perf_config

    walk = git_perf_config.iter_fleet_worktrees(bin_dir)
    if not walk.ok:
        why = walk.reason or "unknown"
        return [CheckItem("fleet-test-env", False, _cap(f"registry walk failed: {why} {walk.detail or ''}"))]

    deadline = time.monotonic() + FLEET_COLLECT_TOTAL_BUDGET_S
    items: list = []
    for entry in walk.items:
        kind, key, root = entry[0], entry[1], Path(entry[2])
        name = f"fleet-test-env:{key}"
        if kind == "missing":
            if len(entry) > 3 and entry[3] == git_perf_config.FLEET_UNMEASURED:
                items.append(CheckItem(name, True, _cap(f"unmeasured: registry path did not answer: {root}"), warn=True))
            else:
                items.append(CheckItem(name, False, _cap(f"registry entry unreachable: {root}")))
            continue
        if kind == "error":
            items.append(CheckItem(name, False, _cap(f"classify failed: {entry[3]}")))
            continue
        prep = touch_registry_path(key, str(root), lambda root=root: _prepare(root), default=None)
        if prep is None:
            items.append(CheckItem(name, True, _cap(f"unmeasured: registry path did not answer: {root}"), warn=True))
            continue
        if not prep.python_repo:
            items.append(CheckItem(name, True, "no python test config"))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            items.append(CheckItem(name, True, "unmeasured: fleet budget exhausted", warn=True))
            continue
        repo_deadline = min(deadline, time.monotonic() + FLEET_REPO_BUDGET_S)
        venv_py = prep.venv_py
        if install and venv_py is not None and prep.deps:
            install_cap = min(FLEET_TEST_DEP_INSTALL_SECS, FLEET_REPO_BUDGET_S - FLEET_PROBE_KILL_CAP_S)
            failed = _install_deps(
                key, venv_py, root, prep.deps, min(install_cap, repo_deadline - time.monotonic())
            )
            if failed is not None:
                items.append(failed)
                continue
            if repo_deadline - time.monotonic() <= 0:
                items.append(CheckItem(name, True, "unmeasured: fleet budget exhausted", warn=True))
                continue
        py = str(venv_py) if venv_py is not None else engine_py
        items.append(_probe(key, py, root, prep, min(FLEET_PROBE_KILL_CAP_S, repo_deadline - time.monotonic())))
    return items


class FleetBaselineError(RuntimeError):
    """The fleet-test-env baseline path cannot be resolved because the settings home is unresolved."""


def baseline_path() -> Path:
    """`<settings-home>/fleet-test-env-baseline.json`; an unresolved settings home raises `FleetBaselineError` naming it."""
    from coordinator_core._settings_home import settings_home

    try:
        return settings_home() / "fleet-test-env-baseline.json"
    except Exception as exc:
        raise FleetBaselineError(f"settings home unresolved, cannot place fleet-test-env baseline: {exc}") from exc


def load_baseline(path: Optional[Path] = None) -> set:
    """Names of the baselined failing items; empty when the file is absent or unreadable."""
    target = path if path is not None else baseline_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return set()
    names = data.get("failing") if isinstance(data, dict) else None
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()


def record_baseline(items: list, path: Optional[Path] = None) -> list:
    """Writes the names of the currently failing `items` to the baseline file; returns the sorted names."""
    target = path if path is not None else baseline_path()
    names = sorted(i.name for i in items if not i.ok)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"failing": names}, indent=2) + "\n", encoding="utf-8")
    return names


def apply_baseline(items: list, names) -> list:
    """A failing item whose name is in `names` becomes ok with detail `baselined: <detail>`; others pass through."""
    known = set(names)
    return [
        CheckItem(i.name, True, f"baselined: {i.detail}") if (not i.ok and i.name in known) else i
        for i in items
    ]


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="fleet-test-env",
    source_module="coordinator_core.install.fleet_test_env",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<fleet-repo>/.venv/",
                    reason=(
                        "_install_deps(): pip-installs the repo's own declared "
                        "dev/test deps into that repo's existing `.venv` (only "
                        "when _venv_python finds one); the pytest spawn is "
                        "--collect-only. Everything lands inside the target "
                        "repo's own venv."
                    ),
                ),
            ),
        ),
        StaticClause(
            entries=(
                WriteSurfaceEntry(
                    kind="file-path",
                    path="<settings-home>/fleet-test-env-baseline.json",
                    reason="record_baseline(): `setup.py --check --record-fleet-test-env-baseline` writes the failing item names.",
                ),
            ),
        ),
    ),
)
