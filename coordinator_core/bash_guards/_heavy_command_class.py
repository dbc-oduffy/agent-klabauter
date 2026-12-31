"""Heavy-command classifier for guard-heavy-command-admission.

classify(command, tool_input, cwd, vitest_worker_cap) -> Classification. Spawn-free and stdlib
plus the two existing guard modules: the UE guard's segment tokenizer decides the `ue` class, and
the DR-088 suite classifier (`check_test_suite_invocation`) decides `test_tier` and the scoped
carve-out. The suite classifier's configured-command containment leg is not consulted (it
resolves repo frontmatter); shape alone decides.

Shapes that never finish or fan out are heavy whatever their target: a watch flag, a vitest run
without `run`, and a package-manager script run across every workspace (`pnpm -r`). Any vitest
run is heavy, a single scoped file included, unless its workers are capped at or under
heavy_admission.vitest_max_workers by `--maxWorkers` or by the repo's vitest/vite config.

TRAP: a scoped run is not a light run. One scoped vitest file has held an 8.6 GB worker.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence

from coordinator_core.bash_guards import check_test_suite_invocation as _suite
from coordinator_core.bash_guards import guard_subagent_heavy_ue_launch as _ue
from coordinator_core.bash_guards._heavy_admission_contract import Classification, HeavyClass
from coordinator_core import request_cwd

#: A command containing none of these (lowercased) is light without tokenizing.
_PREFILTER = (
    "tsc", "typecheck", "build", "test", "jest", "mocha", "jasmine", "ava", "tox", "nox", "make",
    "pester", "cargo", "reindex", "index", "scip-rebuild", "unreal", "runuat", "project_rag",
    "watch", " -w", "recursive", " -r", "workspaces", " -ws",
)

_PM_BASES = frozenset({"npm", "pnpm", "yarn", "bun"})
_PM_RUN_WORDS = frozenset({"run", "run-script"})
_TYPECHECK_BASES = frozenset({"tsc", "vue-tsc"})
_JS_BUILD_BASES = frozenset({"next", "vite"})
_CARGO_BUILD = frozenset({"build", "b"})
_REINDEX_SUBCOMMANDS = frozenset({"reindex", "index", "scip-rebuild"})
_RAG_CLI_BASES = frozenset({"project_rag_cli", "project_rag_cli.py"})
_SHELL_WRAPPERS = frozenset({"cmd", "pwsh", "powershell"})
_WRAPPER_FLAGS = frozenset({"/c", "/k", "-c", "-command"})
_MAX_DEPTH = 4
_WATCH_FLAGS = frozenset({"--watch", "--watchall", "-w"})
_WATCH_RUNNERS = frozenset({"jest", "mocha", "vitest", "ava"})
_RECURSIVE_FLAGS = frozenset({"-r", "--recursive", "--workspaces", "-ws"})
_EXEC_LAUNCHERS = frozenset({"npx", "pnpx", "bunx"})
_PM_EXEC_WORDS = frozenset({"exec", "dlx", "x"})
_LAUNCHER_VALUE_FLAGS = frozenset({"-p", "--package", "--prefix", "-c", "--call", "--filter", "-f"})
_VITEST_RUN_WORDS = frozenset({"run"})
_VITEST_WATCH_WORDS = frozenset({"watch", "dev"})
_VITEST_CONFIGS = tuple(
    "%s.config.%s" % (tool, ext)
    for tool in ("vitest", "vite")
    for ext in ("ts", "mts", "cts", "js", "mjs", "cjs")
)
_MAX_WORKERS_FLAG = "--maxworkers"
# vitest flags that take a separate value, so the value is never read as a test filter.
_VITEST_VALUE_FLAGS = frozenset({
    "--project", "-c", "--config", "-r", "--root", "--dir", "--reporter", "--outputfile", "--pool",
    "--environment", "-t", "--testnamepattern", "--maxworkers", "--minworkers", "--shard", "--mode",
    "--exclude", "--browser", "--coverage.provider", "--retry", "--testtimeout", "--hooktimeout",
})
_TEST_FILE_RE = re.compile(r"\.[cm]?[jt]sx?$", re.IGNORECASE)
_TSC_BUILD_FLAGS = frozenset({"-b", "--build"})
_NOEMIT = "noemit"
_UNBOUNDED = "unbounded"
_BARE_PYTEST = "bare_pytest"
_VERIFY_CLASSES = frozenset({HeavyClass.TEST_TIER, HeavyClass.TYPECHECK})
_MAX_WORKERS_CONFIG_RE = re.compile(r"\bmaxWorkers\s*:\s*(\d+)?")


def _positionals(args: Sequence[str]) -> List[str]:
    return [a for a in args if a and not a.startswith("-")]


def _pm_script(args: Sequence[str]) -> Optional[str]:
    pos = _positionals(args)
    if pos and pos[0].lower() in _PM_RUN_WORDS:
        pos = pos[1:]
    return pos[0].lower() if pos else None


def _unwrap_launcher(argv: Sequence[str]) -> List[str]:
    """argv from the launched binary on, for `npx [flags] bin`, `pnpm exec|dlx bin` and the like.

    TRAP: a flag before the binary (`npx --no-install tsc`, `npx -p typescript tsc`) otherwise
    hides the binary and the command classifies light.
    """
    rest = _skip_flags(list(argv))
    while rest:
        base = _suite._base(rest[0]).lower()
        if base in _EXEC_LAUNCHERS:
            tail = rest[1:]
        elif base in _PM_BASES and len(rest) > 1 and rest[1].lower() in _PM_EXEC_WORDS:
            tail = rest[2:]
        else:
            return rest
        tail = _skip_flags(tail)
        if not tail:
            return rest
        rest = tail
    return rest


def _skip_flags(args: List[str]) -> List[str]:
    """args from the first non-flag on. The suite tokenizer strips `npx` but leaves its flags."""
    j = 0
    while j < len(args) and args[j].startswith("-"):
        j += 2 if args[j].lower() in _LAUNCHER_VALUE_FLAGS and "=" not in args[j] else 1
    return args[j:] if j < len(args) else list(args)


def _vitest_args(argv: Sequence[str]) -> Optional[List[str]]:
    """The arguments after `vitest` when argv runs vitest directly or through a launcher."""
    base = _suite._base(argv[0]).lower()
    if base == "vitest":
        return list(argv[1:])
    rest = list(argv[1:])
    if base in _PM_BASES:
        pos = _positionals(rest)
        if pos and pos[0].lower() in _PM_EXEC_WORDS:
            rest = rest[rest.index(pos[0]) + 1:]
        elif not (pos and pos[0].lower() == "vitest"):
            return None
    elif base not in _EXEC_LAUNCHERS:
        return None
    pos = _positionals(rest)
    if pos and _suite._base(pos[0]).lower() == "vitest":
        return rest[rest.index(pos[0]) + 1:]
    return None


def _flag_int(args: Sequence[str], flag: str) -> Optional[int]:
    for j, tok in enumerate(args):
        low = tok.lower()
        if low.startswith(flag + "="):
            raw = tok.split("=", 1)[1]
        elif low == flag and j + 1 < len(args):
            raw = args[j + 1]
        else:
            continue
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _repo_worker_pin(cwd: Optional[str]) -> Optional[int]:
    """maxWorkers pinned by the nearest vitest/vite config up to the git root: its literal value,
    -1 for a non-literal pin, None for no pin."""
    if not cwd:
        return None
    cur = os.path.abspath(cwd)
    while True:
        for name in _VITEST_CONFIGS:
            try:
                with open(os.path.join(cur, name), encoding="utf-8", errors="replace") as fh:
                    match = _MAX_WORKERS_CONFIG_RE.search(fh.read())
            except OSError:
                continue
            if match is not None:
                return int(match.group(1)) if match.group(1) else -1
        parent = os.path.dirname(cur)
        if os.path.exists(os.path.join(cur, ".git")) or parent == cur:
            return None
        cur = parent


def _vitest_filters(args: Sequence[str]) -> List[str]:
    """Positional filters of a vitest invocation: the run word and every flag value skipped."""
    out: List[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            skip = "=" not in a and a.lower() in _VITEST_VALUE_FLAGS
            continue
        out.append(a)
    if out and out[0].lower() in _VITEST_RUN_WORDS | _VITEST_WATCH_WORDS:
        out = out[1:]
    return out


def _vitest_class(args: Sequence[str], cwd: Optional[str], worker_cap: Optional[int]) -> Optional[HeavyClass]:
    """TEST_TIER unless the run exits on its own, names only explicit test-file paths, and its
    workers are capped under worker_cap.

    TRAP: a vitest filter is a substring match, so a bare word (`vitest run audit`) can select the
    whole suite; only a token naming a script file counts as scoped.
    """
    if not _vitest_bounded(args, cwd, worker_cap):
        return HeavyClass.TEST_TIER
    filters = _vitest_filters(args)
    if not filters or not all(_TEST_FILE_RE.search(f) for f in filters):
        return HeavyClass.TEST_TIER
    return None


def _vitest_bounded(args: Sequence[str], cwd: Optional[str], worker_cap: Optional[int]) -> bool:
    """True when the vitest run exits on its own and its workers are capped at or under worker_cap."""
    low = [a.lower() for a in args]
    pos = [a.lower() for a in _positionals(args)]
    runs_once = (pos and pos[0] in _VITEST_RUN_WORDS) or "--run" in low
    watching = (
        any(a in _WATCH_FLAGS for a in low)
        or (pos and pos[0] in _VITEST_WATCH_WORDS)
        or not runs_once
    )
    if watching or worker_cap is None:
        return False
    workers = _flag_int(args, _MAX_WORKERS_FLAG)
    if workers is None:
        # A flag that is present but not an integer (`50%`) overrides the config pin: unbounded.
        if any(a.lower().split("=", 1)[0] == _MAX_WORKERS_FLAG for a in args):
            return False
        workers = _repo_worker_pin(cwd)
    return workers is not None and workers <= worker_cap


def _jest_unbounded(argv: Sequence[str], worker_cap: Optional[int]) -> bool:
    """True when argv runs jest without --maxWorkers at or under worker_cap."""
    for j, tok in enumerate(argv):
        if _suite._base(tok).lower() == "jest":
            workers = _flag_int(argv[j + 1:], _MAX_WORKERS_FLAG)
            return worker_cap is None or workers is None or workers > worker_cap
    return False


def _watch_or_fanout_class(argv: Sequence[str]) -> Optional[HeavyClass]:
    base = _suite._base(argv[0]).lower()
    args = [a.lower() for a in argv[1:]]
    if base in _WATCH_RUNNERS and any(a in _WATCH_FLAGS for a in args):
        return HeavyClass.TEST_TIER
    if base in _PM_BASES:
        script = _pm_script(argv[1:])
        if script is None:
            return None
        test_script = script.startswith("test")
        if any(a in _RECURSIVE_FLAGS for a in args):
            return HeavyClass.TEST_TIER if test_script else HeavyClass.BUILD
        if test_script and any(a in _WATCH_FLAGS for a in args):
            return HeavyClass.TEST_TIER
    return None


def _is_noemit_tsc(argv: Sequence[str]) -> bool:
    """A one-shot `tsc --noEmit`: no watch, no build mode, and `--noEmit` not set false."""
    if _suite._base(argv[0]) != "tsc":
        return False
    low = [a.lower() for a in argv[1:]]
    if any(a in _WATCH_FLAGS or a in _TSC_BUILD_FLAGS for a in low):
        return False
    if "--noemit=false" in low:
        return False
    i = low.index("--noemit") if "--noemit" in low else -1
    if i < 0:
        return "--noemit=true" in low
    return not (i + 1 < len(low) and low[i + 1] == "false")


def _package_script(cwd: Optional[str], name: str) -> Optional[str]:
    """`scripts.<name>` of the nearest package.json up to the git root; None when absent or unreadable."""
    import json

    if not cwd:
        return None
    cur = os.path.abspath(cwd)
    while True:
        try:
            with open(os.path.join(cur, "package.json"), encoding="utf-8") as fh:
                scripts = json.load(fh).get("scripts")
        except (OSError, ValueError, AttributeError):
            scripts = None
        else:
            value = scripts.get(name) if isinstance(scripts, dict) else None
            return value if isinstance(value, str) else None
        parent = os.path.dirname(cur)
        if os.path.exists(os.path.join(cur, ".git")) or parent == cur:
            return None
        cur = parent


def _is_noemit_pm_typecheck(argv: Sequence[str], cwd: Optional[str]) -> bool:
    """`pnpm typecheck` (or npm/yarn/bun) whose package script is only one-shot `tsc --noEmit`.

    TRAP: a script that chains or calls another script is opaque here, so it stays a plain
    TYPECHECK; only a script every segment of which is a no-emit tsc earns the executor carve-out.
    """
    if _suite._base(argv[0]).lower() not in _PM_BASES or _pm_script(argv[1:]) != "typecheck":
        return False
    if any(a.lower() in _RECURSIVE_FLAGS | _WATCH_FLAGS for a in argv[1:]):
        return False
    script = _package_script(cwd, "typecheck")
    if not script:
        return False
    segments = [_suite._strip_command_prefix(s) for s in _suite._segment_argvs(script)]
    return bool(segments) and all(s and _is_noemit_tsc(_unwrap_launcher(s)) for s in segments)


def _argv_class(argv: Sequence[str]) -> Optional[HeavyClass]:
    base = _suite._base(argv[0])
    args = argv[1:]
    if base in _TYPECHECK_BASES:
        return HeavyClass.TYPECHECK
    fanout = _watch_or_fanout_class(argv)
    if fanout is not None:
        return fanout
    if base in _JS_BUILD_BASES:
        pos = _positionals(args)
        return HeavyClass.BUILD if pos and pos[0].lower() == "build" else None
    if base == "cargo":
        pos = _positionals(args)
        return HeavyClass.BUILD if pos and pos[0].lower() in _CARGO_BUILD else None
    if base in _PM_BASES:
        script = _pm_script(args)
        if script == "typecheck":
            return HeavyClass.TYPECHECK
        if script == "build":
            return HeavyClass.BUILD
        return None
    if base in _RAG_CLI_BASES:
        pos = _positionals(args)
        return HeavyClass.REINDEX if pos and pos[0].lower() in _REINDEX_SUBCOMMANDS else None
    if base.startswith("python") and len(argv) > 1:
        rest = [a for a in args if a.lower() not in ("-u", "-x")]
        if rest and _suite._base(rest[0]) in _RAG_CLI_BASES:
            pos = _positionals(rest[1:])
            if pos and pos[0].lower() in _REINDEX_SUBCOMMANDS:
                return HeavyClass.REINDEX
    return None


def _xdist_workers(args: Sequence[str]) -> bool:
    """True when pytest `args` ask for more than one xdist worker: `-n N`, `-nN`, `--numprocesses N`
    with N an integer above 1, or the open-ended `auto`/`logical`.
    The last count given wins, as in pytest.

    TRAP: a target path does not make an xdist run light; the workers are the footprint.
    """
    heavy = False
    for j, tok in enumerate(args):
        low = tok.lower()
        if low.startswith("--numprocesses="):
            raw = low.split("=", 1)[1]
        elif low == "--numprocesses" or tok == "-n":
            raw = args[j + 1].lower() if j + 1 < len(args) else ""
        elif tok.startswith("-n") and not tok.startswith("--") and len(tok) > 2:
            raw = low[2:].lstrip("=")
        else:
            continue
        if raw in ("auto", "logical"):
            heavy = True
            continue
        try:
            heavy = int(raw) > 1
        except ValueError:
            continue
    return heavy


def _is_xdist_pytest(argv: Sequence[str]) -> bool:
    """argv (prefix already stripped) runs pytest as its command, `pytest ...` or `python -m pytest ...`,
    with xdist workers.

    TRAP: pytest is read only at the runner position, so `echo pytest -n 4` and `tail pytest -n 4`
    stay light."""
    if not argv:
        return False
    base = _suite._base(argv[0]).lower()
    if base in ("pytest", "py.test"):
        return _xdist_workers(argv[1:])
    if base.startswith("python"):
        for j, tok in enumerate(argv[1:-1], start=1):
            if tok == "-m" and _suite._base(argv[j + 1]).lower() == "pytest":
                return _xdist_workers(argv[j + 2:])
    return False


SCOPED_PYTEST_REMEDY = "scoped-pytest --allow <test file> -- <test file>[::node]"


def _pytest_args(argv: Sequence[str]) -> Optional[Sequence[str]]:
    """Arguments after pytest when argv runs it as its command (`pytest` or `python -m pytest`), else None."""
    if not argv:
        return None
    base = _suite._base(argv[0]).lower()
    if base in ("pytest", "py.test"):
        return argv[1:]
    if base.startswith("python"):
        for j, tok in enumerate(argv[1:-1], start=1):
            if tok == "-m" and _suite._base(argv[j + 1]).lower() == "pytest":
                return argv[j + 2:]
    return None


_SPLIT_DRIVE_FLAG_RE = re.compile(r"^(?:-[^=]*=)?[A-Za-z]$")


def _rejoin_split_drive_flags(args: Sequence[str]) -> List[str]:
    # trap: the PowerShell tokenizer cuts a drive-letter path into `<letter>`, `:`, `<rest>`, with or
    # without a `--flag=` prefix (`--flag F : /rest` is the space-separated value form).
    out: List[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if (
            _SPLIT_DRIVE_FLAG_RE.match(tok)
            and i + 2 < len(args)
            and args[i + 1] == ":"
            and args[i + 2][:1] in ("\\", "/")
        ):
            out.append(tok + ":" + args[i + 2])
            i += 3
            continue
        out.append(tok)
        i += 1
    return out


def _rejoin_split_node_ids(args: Sequence[str]) -> List[str]:
    # trap: the PowerShell tokenizer cuts `file.py::test` at its colons (`file.py`, `:`, `:test`; `file.py:`, `:test`).
    out: List[str] = []
    for tok in args:
        prev = out[-1] if out else ""
        if (
            prev
            and not prev.startswith("-")
            and prev.split("::", 1)[0].rstrip(":").lower().endswith(".py")
            and tok
            and not tok.startswith("-")
            and (tok.startswith(":") or prev.endswith(":"))
        ):
            out[-1] = prev + tok
        else:
            out.append(tok)
    return out


def _pytest_targets(args: Sequence[str]) -> List[str]:
    targets: List[str] = []
    skip = False
    after_dashdash = False
    for tok in _rejoin_split_node_ids(_rejoin_split_drive_flags(args)):
        if after_dashdash:
            targets.append(tok)
        elif skip:
            skip = False
        elif tok == "--":
            after_dashdash = True
        elif tok.startswith("-"):
            skip = tok in _suite._PYTEST_VALUE_FLAGS
        else:
            targets.append(tok)
    return targets


#: A pytest naming more explicit test files than this is a suite by another name.
_SCOPED_PYTEST_MAX_FILES = 12


def _is_unscoped_plain_pytest(argv: Sequence[str]) -> bool:
    """argv runs pytest as its command with no more than one worker and other than exactly one
    file target (a lone directory is unbounded).

    The collection is the footprint; `SCOPED_PYTEST_REMEDY` is the admitted launcher. TRAP: a lone
    directory target collects everything under it, so only a `.py` file part (nodeid allowed) is
    scoped; pytest is read only at the runner position, so `echo pytest a b` stays light, and the
    launcher's own argv is not a pytest runner here, it admits itself."""
    args = _pytest_args(argv)
    if args is None or _xdist_workers(args):
        return False
    targets = _pytest_targets(args)
    return len(targets) != 1 or not targets[0].split("::", 1)[0].lower().endswith(".py")


def _is_few_file_pytest(argv: Sequence[str]) -> bool:
    """argv runs pytest on 2..N explicit `.py` file targets (nodeids allowed) with no xdist
    fan-out: a bounded run, light for admission though still a bare multi-file pytest."""
    args = _pytest_args(argv)
    if args is None or _xdist_workers(args):
        return False
    targets = _pytest_targets(args)
    return 1 < len(targets) <= _SCOPED_PYTEST_MAX_FILES and all(
        t.split("::", 1)[0].lower().endswith(".py") for t in targets)


_PYTEST_LAUNCHERS = frozenset({"pytest", "py.test", "scoped-pytest", "scoped_pytest"})


def _is_python_argv(argv: Sequence[str]) -> bool:
    """argv launches the python interpreter or a pytest runner as its command."""
    if not argv:
        return False
    base = _suite._base(argv[0]).lower()
    return base.startswith("python") or base in _PYTEST_LAUNCHERS


def _flat_argvs(command: str, depth: int = 0) -> List[List[str]]:
    """Every segment's argv, with prefixes stripped, launchers unwrapped and shell wrappers expanded."""
    out: List[List[str]] = []
    for segment in _suite._segment_argvs(command):
        argv = _suite._strip_command_prefix(segment)
        if not argv:
            continue
        inner = _wrapped_command(argv) if depth < _MAX_DEPTH else None
        if inner is not None:
            out.extend(_flat_argvs(inner, depth + 1))
        else:
            out.append(_unwrap_launcher(argv))
    return out


def runs_python_only(command: Any, tool_input: Any = None, cwd: Optional[str] = None) -> bool:
    """True when `command` launches python or pytest and every other segment is light.

    Admission never denies an agent's python run (`guard_heavy_command_admission._admit`). A
    segment that is not python is judged by the classifier alone, so `python x.py && tsc` is not
    python-only and its typecheck still meets the gates."""
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        argvs = _flat_argvs(command)
        if not any(_is_python_argv(a) for a in argvs):
            return False
        for argv in argvs:
            if _is_python_argv(argv):
                continue
            rest = classify(" ".join(shlex.quote(t) for t in argv), tool_input, cwd)
            if rest.heavy_class is not None or rest.scoped:
                return False
    except Exception:
        return False
    return True


def _wrapped_command(argv: Sequence[str]) -> Optional[str]:
    if _suite._base(argv[0]) not in _SHELL_WRAPPERS:
        return None
    for j, tok in enumerate(argv[1:], start=1):
        if tok.lower() in _WRAPPER_FLAGS and j + 1 < len(argv):
            return " ".join(argv[j + 1:])
    return None


def _scan(
    command: str,
    testpaths: Sequence[str],
    cwd: Optional[str],
    depth: int,
    found: List[Any],
    worker_cap: Optional[int],
) -> None:
    for segment in _suite._segment_argvs(command):
        argv = _suite._strip_command_prefix(segment)
        if not argv:
            continue
        inner = _wrapped_command(argv) if depth < _MAX_DEPTH else None
        if inner is not None:
            _scan(inner, testpaths, cwd, depth + 1, found, worker_cap)
            continue
        argv = _unwrap_launcher(argv)
        vitest = _vitest_args(argv)
        if vitest is not None:
            heavy = _vitest_class(vitest, cwd, worker_cap)
            found.append(heavy if heavy is not None else "scoped")
            if not _vitest_bounded(vitest, cwd, worker_cap):
                found.append(_UNBOUNDED)
            continue
        heavy = _argv_class(argv)
        if heavy is not None:
            found.append(heavy)
            if heavy is HeavyClass.TYPECHECK and (
                _is_noemit_tsc(argv) or _is_noemit_pm_typecheck(argv, cwd)
            ):
                found.append(_NOEMIT)
            if _watch_or_fanout_class(argv) is not None or any(
                a.lower() in _WATCH_FLAGS for a in argv[1:]
            ) or _jest_unbounded(argv, worker_cap):
                found.append(_UNBOUNDED)
            continue
        pytest_args = _pytest_args(argv)
        if pytest_args is not None and _suite._pytest_prints_info_only(pytest_args):
            continue  # collects nothing, whatever its targets or workers; the other segments decide
        if _is_few_file_pytest(argv):
            found.append("scoped")
            found.append(_BARE_PYTEST)
        elif _is_xdist_pytest(argv) or _is_unscoped_plain_pytest(argv):
            found.append(HeavyClass.TEST_TIER)
            found.append(_UNBOUNDED)
            found.append(_BARE_PYTEST)
        elif _suite._classify_tokens(argv, testpaths, cwd) is not None:
            found.append(HeavyClass.TEST_TIER)
            if _jest_unbounded(argv, worker_cap):
                found.append(_UNBOUNDED)
        elif _suite._runner_recognized(argv):
            found.append("scoped")


_PRECEDENCE = (
    HeavyClass.UE, HeavyClass.TYPECHECK, HeavyClass.BUILD, HeavyClass.REINDEX, HeavyClass.TEST_TIER,
)


def classify(
    command: Any,
    tool_input: Any = None,
    cwd: Optional[str] = None,
    vitest_worker_cap: Optional[int] = None,
    dispatched: bool = False,
) -> Classification:
    """Heavy class of `command`; `scoped` is True only for a command whose sole runner footprint
    is an explicit test-target run or a worker-capped vitest run. `background` mirrors
    `tool_input["run_in_background"]`. `cwd` is the payload's; `vitest_worker_cap` None makes
    every vitest run heavy. An inline python probe is light. `dispatched` is True for a caller
    with an agent_id: only then does a UE launch use the wide reading of the launch guard
    (positional `pwsh` script, `timeout`, `Start-Process` arguments), so the main thread's
    class never changes."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    background = ti.get("run_in_background") is True
    light = Classification(None, False, background)
    if not isinstance(command, str) or not command.strip():
        return light
    low = command.lower()
    if not any(s in low for s in _PREFILTER + _ue._PY_PREFILTER):
        return light
    try:
        if _ue.launches_heavy(command, wide=dispatched):
            return Classification(HeavyClass.UE, False, background)
        if not isinstance(cwd, str) or not cwd:
            cwd = ti.get("cwd") if isinstance(ti.get("cwd"), str) else request_cwd.current()
        found: List[Any] = []
        _scan(command, _suite._read_testpaths(cwd), cwd, 0, found, vitest_worker_cap)
    except Exception:
        return light
    heavies = [f for f in found if isinstance(f, HeavyClass)]
    noemit = bool(heavies) and all(f is HeavyClass.TYPECHECK for f in heavies) and (
        found.count(_NOEMIT) == len(heavies)
    )
    bounded = bool(heavies) and _UNBOUNDED not in found and all(f in _VERIFY_CLASSES for f in heavies)
    for cls in _PRECEDENCE:
        if cls in found:
            return Classification(cls, False, background, noemit, bounded, _BARE_PYTEST in found)
    return Classification(None, "scoped" in found, background, False, False, _BARE_PYTEST in found)


@dataclass(frozen=True)
class SpawnAdmission:
    """Verdict of `admit_before_spawn`; `reason` is one path-free line safe for a ceremony detail."""

    admitted: bool
    reason: str
    key: str
    peak_gib: float
    readback: Optional[dict] = None


def _load_box_memory_host() -> Any:
    """`box_memory_host` by file path: it lives in bin/lib, which is not a package. Tries the
    agent-klabauter layout (`coordinator/bin/lib`) then the OSS mirror layout (`bin/lib`)."""
    import importlib.util
    import sys
    from pathlib import Path

    from coordinator_core.bin_lib_binding import exec_module_bin_bound

    cached = sys.modules.get("box_memory_host")
    if cached is not None and hasattr(cached, "admit"):
        return cached
    root = Path(__file__).resolve().parents[2]
    for lib in (root / "coordinator" / "bin" / "lib", root / "bin" / "lib"):
        path = lib / "box_memory_host.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("box_memory_host", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules["box_memory_host"] = module  # its @dataclass classes resolve through it
            try:
                exec_module_bin_bound(spec.loader, module, str(lib.parent))
            except BaseException:
                sys.modules.pop("box_memory_host", None)
                raise
            return module
    raise ImportError("box_memory_host.py not found under coordinator/bin/lib or bin/lib")


def _trim_file_cache(host: Any) -> Optional[str]:
    """The host's file-cache trim result line, or None when the host has no trim, it did not fire,
    or it raised. A None means nothing changed, so the caller skips the re-measure."""
    trim = getattr(host, "trim_file_cache", None)
    if trim is None:
        return None
    try:
        return trim()
    except Exception:
        return None


def _wait_for_slot(key: str, peak_gib: float, session_id: str, wait_kw: dict) -> Optional[dict]:
    """The Group EM slot wait for a HOLD on a step over the slot threshold; None when the peak is
    at or under it or no session resolves (the HOLD stands)."""
    from coordinator_core.group_em import slot_wait

    if peak_gib * 1024 <= slot_wait.SLOT_THRESHOLD_MB:
        return None
    sid = session_id
    if not sid:
        from coordinator_core.session import core

        sid = core.resolve_session_id()
    if not sid:
        return None
    return slot_wait.request_and_wait(sid, key, peak_gib * 1024, **wait_kw)


#: Seconds between two decisions of a small step that waits for room.
#: trap: one decision reads the whole process table and holds the admission lock, about a second of processor time.
_ROOM_POLL_S = 30.0


def _room_wait_s(peak_gib: float, wait_kw: Optional[dict]) -> float:
    """Seconds a refused step at or under the slot threshold waits for room: its caller's `timeout_s`.
    0 without one, and for a larger step, which waits for the Group EM's slot instead."""
    from coordinator_core.group_em import slot_wait

    if not wait_kw or "timeout_s" not in wait_kw or peak_gib * 1024 > slot_wait.SLOT_THRESHOLD_MB:
        return 0.0
    return max(0.0, float(wait_kw["timeout_s"]))


def _wait_for_room(host: Any, decide: Any, verdict: Any, status: Any, wait_s: float) -> tuple[Any, Any]:
    """The first admitting `(verdict, status)` within `wait_s` seconds, else the one taken at the deadline.
    A reading that is short before any reservation is subtracted asks for no decision."""
    deadline = time.monotonic() + wait_s
    while verdict is not None and not verdict.admit and (left := deadline - time.monotonic()) > 0:
        time.sleep(min(_ROOM_POLL_S, left))
        if time.monotonic() < deadline and host.read_memory_status().avail_phys < verdict.need_avail:
            continue
        verdict, status = decide()
    return verdict, status


def _holders_suffix(host: Any, adm_path: Any) -> str:
    """`; holders: session run pid=N image GiB, ...` for the top 3 reservations; empty when the
    host lacks `top_holders`, none hold, or the read fails. Image is a basename: the reason is path-free."""
    try:
        rows = host.top_holders(adm_path, 3)
        parts = []
        for r in rows:
            image = os.path.basename(str(r.get("image") or "?").replace("\\", "/"))
            parts.append("%s %s pid=%s %s %sGiB" % (
                r.get("session_id"), r.get("run"), r.get("pid"), image,
                round(r["bytes"] / host.GIB, 1)))
        return "; holders: " + ", ".join(parts) if parts else ""
    except Exception:
        return ""


_IN_ENGINE: contextvars.ContextVar[bool] = contextvars.ContextVar("box_memory_in_engine", default=False)


@contextlib.contextmanager
def in_engine():
    """Mark the enclosed body as running inside the engine: a PermissionError arm there takes the
    advisory path instead of dialing the engine again."""
    token = _IN_ENGINE.set(True)
    try:
        yield
    finally:
        _IN_ENGINE.reset(token)


def _record_advisory(key: str, pid: Optional[int]) -> None:
    """Best-effort telemetry row for an advisory admit; a failed write never changes the verdict."""
    try:
        from coordinator_core.warm import telemetry

        telemetry.record_sandbox_advisory_admit(key=key, pid=pid)
    except Exception:
        pass


def _engine_call(method: str, params: dict) -> Optional[dict]:
    """One warm-engine JSON-RPC call from inside a sandbox; None when the engine is unreachable.
    `hook_path=True`: a miss goes cold at once and never boots an engine that would inherit the
    sandbox token. Imported lazily to keep the default path's import budget.
    Callers on a PermissionError arm gate on `_IN_ENGINE` first: inside the engine this would recurse."""
    try:
        from coordinator_core.warm.client import try_warm_dispatch

        return try_warm_dispatch(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, hook_path=True)
    except Exception:
        return None


def _admit_via_engine(
    key: str, peak_gib: float, register_pid: Optional[int], session_id: str,
) -> SpawnAdmission:
    """The sandbox PermissionError arm of `admit_before_spawn`: the engine, which runs outside the
    sandbox, measures and reserves. A served error refuses; an unreachable engine admits with an
    advisory and records telemetry."""
    params: dict = {"key": key, "default_peak_gib": peak_gib}
    if register_pid is not None:
        params["register_pid"] = register_pid
    if session_id:
        params["session_id"] = session_id
    reply = None if _IN_ENGINE.get() else _engine_call("box_memory.admit", params)
    if reply is None:
        _record_advisory(key, register_pid)
        return SpawnAdmission(
            True, "ADMIT %s: advisory, memory unreadable under sandbox and engine unreachable" % key,
            key, peak_gib)
    result = reply.get("result")
    if not isinstance(result, dict):
        code = (reply.get("error") or {}).get("code") if isinstance(reply.get("error"), dict) else None
        return SpawnAdmission(False, "memory unreadable via engine (%s)" % code, key, peak_gib)
    return SpawnAdmission(
        bool(result.get("admitted")), str(result.get("reason") or ""), key,
        float(result.get("peak_gib", peak_gib)))


def admit_before_spawn(
    key: str,
    default_peak_gib: float,
    host: Any = None,
    register_pid: Optional[int] = None,
    wait_kw: Optional[dict] = None,
    session_id: str = "",
    cores: int = 1,
) -> SpawnAdmission:
    """The one admit-before-spawn chokepoint for a heavy subprocess an engine op or ceremony launches.

    Peak is the larger of `default_peak_gib` and the recorded peak for `key`; the verdict is
    `box_memory_host.admit` over measured memory net of peers' reserved headroom, the same
    arithmetic as `box-memory-snapshot --admit-peak`. An unreadable reading refuses (fail-closed),
    except a PermissionError from the host (a restricted sandbox token): the warm engine then
    measures and reserves (`box_memory.admit`, no slot wait), and only an unreachable engine admits
    with an advisory reason plus a telemetry row.
    Call before the spawn; `register_spawn` after it reserves the child's headroom.
    `register_pid` registers that pid on admit. `host` is a test seam for the host module.
    `wait_kw` (None = refuse at once) is the `slot_wait.request_and_wait` deadline kwargs: on a
    HOLD for a peak over the slot threshold with a resolvable `session_id`, the Group EM's slot
    grant is awaited and admits; a missing grant keeps the refusal. A HOLD at or under the threshold
    waits up to `timeout_s` for the memory itself, says so once on stderr, and is refused after it.

    A HOLD on the available-memory clause first fires the host's file-cache trim (once, never
    looped) and re-measures: active system file cache is not counted as available on Windows, and
    a 40 GiB cache once refused every launch on a box a trim restored at once. Only the breach
    path pays the trim; an admit never does.

    `cores` is the leg's declared core count (undeclared = 1), placement telemetry only: cores over
    the box budget add a `cpu advisory` clause to an ADMIT and never refuse or hold."""
    try:
        return _admit_local(key, default_peak_gib, host, register_pid, wait_kw, session_id, cores)
    except PermissionError:
        return _admit_via_engine(key, float(default_peak_gib), register_pid, session_id)


def _own_grant_credit(host: Any, adm_path: Any, key: str, peak_gib: float, session_id: str) -> int:
    """Bytes of the caller's OWN grant-held reservation (same run `key`, no pid, issued under the
    grant the caller's live Group EM slot holds) that admission must not subtract from the caller's
    own request: the same selection `box-memory-snapshot --run` credits via
    `host.admit_selected_reservation`. Caller must hold the admission lock. Every foreign
    reservation, and any grant that is not live, covering or authenticated, credits 0. Never raises."""
    try:
        from coordinator_core.group_em import box_registry, slot_grant

        sid = box_registry.admission_session_id(session_id or None)
        grant = slot_grant.own_admission_selector(sid, key, peak_gib * 1024)["grant"]
        rows = host._holdings(
            adm_path, host.tree_rss_mb, host.pid_alive, host.pid_create_time, host.pid_image, time.time)
        held = sum(
            r["bytes"] for r in rows
            if r["pid"] is None and r["session_id"] == sid and r["run"] == key
            and r.get("grant_issuer_session_id") == grant.get("issuer_session_id"))
        return max(0, min(held, int(grant["declared_peak_mb"] * 1024 ** 2)))
    except Exception:
        return 0


def _ancestor_credit(host: Any, adm_path: Any, key: str, peak_gib: float) -> tuple[list, int]:
    """`(credited ancestor pids, bytes)` of live reservations a process ancestor of this one holds for
    the same run or command `key`, charged once as max(parent, child) via `host.ancestor_credit`.
    Caller holds the admission lock. A host without it, or any failure, credits 0. Never raises."""
    try:
        credit_fn = getattr(host, "ancestor_credit", None)
        if credit_fn is None:
            return [], 0
        credit, info = credit_fn(adm_path, key, os.getpid(), int(peak_gib * host.GIB))
        return list(info.get("credited_pids") or []), max(0, int(credit))
    except Exception:
        return [], 0


def _with_readback(
    verdict: Any, host: Any, adm_path: Any, key: str, peak_gib: float, session_id: str, status: Any,
    own_credit: int, ancestor_pids: list, ancestor_credit: int,
) -> Any:
    """`verdict` carrying the typed refusal readback (caller, ancestry, every contributor classed own,
    credited-ancestor or foreign). Caller holds the admission lock. A host without `build_readback`, or any
    failure, returns `verdict` unchanged. Never raises."""
    try:
        build = getattr(host, "build_readback", None)
        if build is None:
            return verdict
        rows = host._holdings(
            adm_path, host.tree_rss_mb, host.pid_alive, host.pid_create_time, host.pid_image, time.time)
        own_rows = []
        if own_credit > 0:
            from coordinator_core.group_em import box_registry

            sid = box_registry.admission_session_id(session_id or None)
            own_rows = [r for r in rows if r["pid"] is None and r["run"] == key and r["session_id"] == sid]
        pid = os.getpid()
        ancestors = host.ancestor_pids(pid) if hasattr(host, "ancestor_pids") else []
        readback = build(
            rows, time.time(), pid=pid, run=key, command_key=key, ancestors=ancestors,
            credited_pids=ancestor_pids, own_rows=own_rows, need_bytes=int(verdict.need_avail), status=status,
            credited_bytes=own_credit + ancestor_credit)
        return dataclasses.replace(verdict, readback=readback)
    except Exception:
        return verdict


def _admit_local(
    key: str,
    default_peak_gib: float,
    host: Any = None,
    register_pid: Optional[int] = None,
    wait_kw: Optional[dict] = None,
    session_id: str = "",
    cores: int = 1,
) -> SpawnAdmission:
    """`admit_before_spawn`'s local body, also the body of the engine op `box_memory.admit`.
    A PermissionError propagates: the caller owns the engine fallback, so there is no recursion."""
    peak_gib = float(default_peak_gib)
    try:
        host = host or _load_box_memory_host()
        adm_path = host.admission_file()
        recorded = host.read_recorded_peak(adm_path, key)
        peak_gib = max(peak_gib, recorded or 0.0)

        def decide() -> tuple[Any, Any]:
            status = host.read_memory_status()
            # TRAP: with a pid to register, the reservation read and the START write share one lock,
            # or two callers both read zero reservations and both admit.
            # A host without `admission_lock` (older box_memory_host) degrades to no lock, not a refusal.
            lock = getattr(host, "admission_lock", None) if register_pid is not None else None
            with (lock(adm_path) if lock is not None else contextlib.nullcontext()):
                # trap: process headroom older than 10 minutes is not subtracted.
                # A host without that split (tests) uses the full ledger.
                decider = getattr(host, "decision_reserved_bytes", None)
                reserved = decider(adm_path) if decider is not None else host.reserved_bytes(adm_path)
                own_credit = _own_grant_credit(host, adm_path, key, peak_gib, session_id)
                reserved = max(0, reserved - own_credit)
                ancestor_pids, ancestor_credit = _ancestor_credit(host, adm_path, key, peak_gib)
                reserved = max(0, reserved - ancestor_credit)
                status = dataclasses.replace(
                    status,
                    avail_phys=max(0, status.avail_phys - reserved),
                    commit_used=status.commit_used + reserved,
                )
                verdict = host.admit(int(peak_gib * host.GIB), status)
                if not verdict.admit:
                    verdict = _with_readback(
                        verdict, host, adm_path, key, peak_gib, session_id, status, own_credit,
                        ancestor_pids, ancestor_credit)
                # A host without the CPU axis (older box_memory_host) degrades to memory-only.
                with_cpu = getattr(host, "_with_cpu_axis", None)
                reserved_cores = getattr(host, "reserved_cores", None)
                ordinary_workflow = getattr(host, "is_workflow_process", lambda _: False)(key)
                if not ordinary_workflow and with_cpu is not None and reserved_cores is not None:
                    # TRAP: a stage registers the pid its driver already reserved under; leaving the driver's row in
                    # makes the run refuse itself. A host predating `exclude_pid` counts it (the old behaviour).
                    try:
                        held_cores = reserved_cores(adm_path, exclude_pid=register_pid, exclude_pids=ancestor_pids)
                    except TypeError:
                        try:
                            held_cores = reserved_cores(adm_path, exclude_pid=register_pid)
                        except TypeError:
                            held_cores = reserved_cores(adm_path)
                    verdict = with_cpu(verdict, cores, held_cores, None)
                if verdict.admit and register_pid is not None:
                    if not _register_for_admit(key, peak_gib, register_pid, host, cores):
                        return None, status
            return verdict, status

        def hold_text() -> str:
            return "HOLD %s: need %sGiB avail, %sGiB free after reservations%s" % (
                key, round(verdict.need_avail / host.GIB, 1), round(status.avail_phys / host.GIB, 1),
                _holders_suffix(host, adm_path))

        waited = ""
        verdict, status = decide()
        # The trim runs outside the admission lock: it can wait seconds on the task, and the lock
        # serialises every peer's admit.
        if verdict is not None and not verdict.admit and getattr(verdict, "avail_ok", None) is not True:
            if _trim_file_cache(host) is not None:
                verdict, status = decide()
        room_s = _room_wait_s(peak_gib, wait_kw)
        if verdict is not None and not verdict.admit and room_s > 0:
            print("[admission] waiting up to %ds for memory: %s" % (room_s, hold_text()), file=sys.stderr, flush=True)
            began = time.monotonic()
            verdict, status = _wait_for_room(host, decide, verdict, status, room_s)
            waited = "; waited %ds for memory" % (time.monotonic() - began)
        if verdict is None:
            return SpawnAdmission(False, "memory reservation write failed", key, peak_gib)
    except PermissionError:
        raise
    except Exception as exc:
        return SpawnAdmission(False, "memory unreadable (%s)" % type(exc).__name__, key, peak_gib)
    if not verdict.admit:
        hold = hold_text() + waited
        readback = getattr(verdict, "readback", None)
        if readback:
            hold += "; " + getattr(verdict, "readback_text", "")
        granted = _wait_for_slot(key, peak_gib, session_id, wait_kw) if wait_kw is not None else None
        if not (granted and granted.get("admitted")):
            reason = hold if not granted else "%s; slot wait: %s" % (hold, granted.get("reason"))
            return SpawnAdmission(False, reason, key, peak_gib, readback)
        if register_pid is not None:
            if not _register_for_admit(key, peak_gib, register_pid, host, cores):
                return SpawnAdmission(False, "memory reservation write failed", key, peak_gib)
        return SpawnAdmission(True, "ADMIT %s: slot %s" % (key, granted.get("reason")), key, peak_gib)
    advisory = getattr(verdict, "cpu_advisory_text", "")
    return SpawnAdmission(
        True, "ADMIT %s: peak %sGiB%s%s" % (key, round(peak_gib, 1), waited, "; " + advisory if advisory else ""),
        key, peak_gib)


def admit_before_spawn_in_process(key: str, default_peak_gib: float) -> SpawnAdmission:
    """`admit_before_spawn` for a caller already running in the engine process: a PermissionError
    admits with an advisory, never dials the engine, so the call reaches no warm-server spawn."""
    try:
        return _admit_local(key, default_peak_gib)
    except PermissionError:
        _record_advisory(key, None)
        return SpawnAdmission(
            True, "ADMIT %s: advisory, memory unreadable under sandbox" % key, key, float(default_peak_gib))


def _register_for_admit(key: str, peak_gib: float, pid: int, host: Any, cores: int = 1) -> bool:
    """`_admit_local`'s reservation write. Inside the engine a PermissionError is an advisory and a
    refusal; elsewhere it propagates, so `admit_before_spawn` dials `box_memory.admit` once with
    `register_pid` and the engine reserves."""
    try:
        host = host or _load_box_memory_host()
        # `cores` rides only when declared, so a host whose register_command predates it still works.
        extra = {"cores": cores} if cores != 1 else {}
        host.register_command(host.admission_file(), key, pid, peak_gib, **extra)
        return True
    except PermissionError:
        if _IN_ENGINE.get():
            _record_advisory(key, pid)
            return False
        raise
    except Exception:
        return False


def register_spawn(key: str, peak_gib: float, pid: int, host: Any = None, cores: int = 1) -> bool:
    """Reserve headroom until exit; report write failure without raising. `cores` re-declares the
    leg's cores on the child's row (the local arm only; the engine `box_memory.register` arm names none)."""
    try:
        host = host or _load_box_memory_host()
        extra = {"cores": cores} if cores != 1 else {}
        host.register_command(host.admission_file(), key, pid, peak_gib, **extra)
        return True
    except PermissionError:
        if _IN_ENGINE.get():
            _record_advisory(key, pid)
            return False
        reply = _engine_call("box_memory.register", {"key": key, "peak_gib": peak_gib, "pid": pid})
        result = reply.get("result") if reply else None
        return bool(isinstance(result, dict) and result.get("ok"))
    except Exception:
        return False


def release_spawn(key: str, pid: int, host: Any = None) -> None:
    """Free the reservation `register_spawn` took for (key, pid); never raises."""
    try:
        host = host or _load_box_memory_host()
        host.release_command(host.admission_file(), key, pid)
    except PermissionError:
        if _IN_ENGINE.get():
            _record_advisory(key, pid)
            return
        _engine_call("box_memory.release", {"key": key, "pid": pid})
    except Exception:
        pass
