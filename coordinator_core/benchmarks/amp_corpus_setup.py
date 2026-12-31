"""Per-axis process time and spawn count of the amplification gates' corpus setup.

Each (gate, impl, axis) is measured in its own fresh interpreter, inside a memory-capped job:
`budgeted/uncached` is `_build_corpus_uncached`, `budgeted/incremental` is `corpus_incremental`,
`per-item/incremental` is `scan_incremental`. Axes: cold (empty cache), warm-unchanged (cache from
the cold run), warm-one-edit (a copied scoped tree, one file rewritten). Process time is
`time.process_time` for the first call and `in_process_time_ms` for the steady state; spawns come
from `benchmarks.spawn_counter`. An implementation that does not exist yet reports `not_implemented`.
`--pytest-process` measures whole fresh `python -m pytest <gate module>` processes (tree process
time and procs from `single_invocation_tree_process_time`, plus `ast.parse` calls in the session).
`--profile` adds, per run, process time split by startup / collection / each test phase, `ast.parse`
calls by immediate caller, and spawn audit events by test; plus one separate cProfile run that names
functions (its time is inflated, so only shares are kept). `--before-ref REF` serves the gate modules
(and every `coordinator_core/tests` helper changed between REF and `LANDED_REF`) from REF through a
`sys.meta_path` finder, with the pytest cache redirected, to measure the pre-change whole process.

    python coordinator_core/benchmarks/amp_corpus_setup.py [--gate budgeted|per-item|all] [--json]
    python coordinator_core/benchmarks/amp_corpus_setup.py --pytest-process [FILE ...] [--repeat 2]
        [--profile] [--before-ref REF]
"""

from __future__ import annotations

import argparse
import ast
import collections
import contextlib
import cProfile
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import pstats
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterator
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise  # noqa: E402

AXES = ("cold", "warm-unchanged", "warm-one-edit")
PLAN = (
    ("budgeted", "uncached", ("cold",)),
    ("budgeted", "incremental", AXES),
    ("per-item", "incremental", AXES),
)
GATE_MODULES = {
    "budgeted": "coordinator_core.tests.test_no_uncounted_spawn_on_budgeted_path",
    "per-item": "coordinator_core.tests.test_no_unbatched_per_item_git_spawn",
}
PLUGIN = "coordinator_core.benchmarks.amp_corpus_setup"
BAR_MS = 500.0
EDIT_TARGET = "coordinator_core/atomic_replace.py"
MEMORY_CAP_BYTES = 8 << 30
WORKER_TIMEOUT_S = 900
PARSE_COUNT_ENV = "AMP_CORPUS_SETUP_PARSE_COUNT_FILE"


PROFILE_ENV = "AMP_CORPUS_SETUP_PROFILE_FILE"
CPROFILE_ENV = "AMP_CORPUS_SETUP_CPROFILE_FILE"
BEFORE_ENV = "AMP_CORPUS_SETUP_BEFORE_MANIFEST"
# The commit that landed the persisted-index gate; `--before-ref` serves files changed between REF and it.
LANDED_REF = "56c91a1610"
TESTS_PKG = "coordinator_core/tests/"
SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.system", "os.spawn", "os.posix_spawn", "os.startfile"})
DIGEST_SOURCES = (
    *(TESTS_PKG + n for n in (
        "__init__.py",
        "_amp_scan_store.py",
        "_amp_scan_incremental.py",
        "_amp_corpus_incremental.py",
        "test_no_unbatched_per_item_git_spawn.py",
        "test_no_uncounted_spawn_on_budgeted_path.py",
    )),
    "coordinator_core/atomic_replace.py",
    *("coordinator_core/spawn_policy/" + n for n in (
        "__init__.py", "allowlist.py", "detect.py", "marker_check.py", "spawn_names.py", "wrapper_resolution.py",
    )),
)


class _ParseCounter:
    """Counts `ast.parse` calls between `install` and `remove`; `on_call(caller_frame)` sees each one."""

    def __init__(self, on_call: Callable | None = None) -> None:
        self.count = 0
        self._real = ast.parse
        self._on_call = on_call

    def install(self) -> None:
        self._real = ast.parse

        def counting(*args, **kwargs) -> ast.AST:
            self.count += 1
            if self._on_call is not None:
                name = kwargs.get("filename", args[1] if len(args) > 1 else "")
                self._on_call(sys._getframe(1), os.fspath(name) if isinstance(name, (str, os.PathLike)) else "")
            return self._real(*args, **kwargs)

        setattr(ast, "parse", counting)

    def remove(self) -> None:
        setattr(ast, "parse", self._real)


def _rel(path: str) -> str:
    try:
        return Path(path).resolve().relative_to(_REPO).as_posix()
    except (ValueError, OSError):
        return path


_SPAWN_WRAPPER_FILES = frozenset(
    {"subprocess.py", "os.py", "amp_corpus_setup.py", "contextlib.py", "spawn_counter.py"}
)
HARNESS_FLOOR = "harness_floor"
FIXTURE_PARSE = "fixture_outside_repo"
SOURCE_STRING_PARSE = "source_string"
SCOPE_FILE_PARSE = "scope_file_parsed"


def classify_parse(caller: str, parsed: str, scope_roots: tuple[str, ...]) -> str:
    """Where one `ast.parse` call belongs: pytest and `inspect` themselves (`harness_floor`), a file
    outside the repo such as a tmp_path fixture (`fixture_outside_repo`), a source string
    (`source_string`), or a repo file under `scope_roots`, which the persisted index serves
    (`scope_file_parsed`, the class that must stay empty). `caller` and `parsed` are `_rel` forms."""
    if os.path.isabs(caller):
        return HARNESS_FLOOR
    if not parsed or parsed == "<source string>":
        return SOURCE_STRING_PARSE
    if os.path.isabs(parsed):
        return FIXTURE_PARSE
    if any(parsed == root or parsed.startswith(root + "/") for root in scope_roots):
        return SCOPE_FILE_PARSE
    return FIXTURE_PARSE


def _parse_classes() -> dict[str, dict[str, int]]:
    mod = sys.modules.get(GATE_MODULES["per-item"])
    roots = tuple(getattr(mod, "_GATE_SCOPE_ROOTS", ()))
    classes: dict[str, dict[str, int]] = collections.defaultdict(dict)
    for entry, count in _PROFILE.parse_files.items():
        caller, _, parsed = entry.partition(" -> ")
        bucket = classes[classify_parse(caller, parsed, roots)]
        bucket[caller] = bucket.get(caller, 0) + count
    return dict(classes)


def _spawn_caller() -> str:
    """The audit event's immediate caller: the nearest stack frame outside `subprocess`/`os` and this plugin."""
    frame = sys._getframe(2)
    while frame is not None and os.path.basename(frame.f_code.co_filename) in _SPAWN_WRAPPER_FILES:
        frame = frame.f_back
    if frame is None:
        return "<unknown>"
    return f"{_rel(frame.f_code.co_filename)}::{frame.f_code.co_name}:{frame.f_lineno}"


class _Profile:
    """Session-wide attribution state of the plugin: process time and `ast.parse`/spawn counts by phase."""

    def __init__(self) -> None:
        self.t_import = time.process_time()
        self.enabled = bool(os.environ.get(PROFILE_ENV))
        self.config = None
        self.phase: tuple[str, str] = ("startup", "")
        self.active = False
        self.ms: dict[tuple[str, str], float] = collections.defaultdict(float)
        self.parse_callers: collections.Counter = collections.Counter()
        self.parse_by_phase: collections.Counter = collections.Counter()
        self.spawn_events: collections.Counter = collections.Counter()
        self.spawn_by_phase: collections.Counter = collections.Counter()
        self.spawn_labels: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.spawn_callers: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.parse_files: collections.Counter = collections.Counter()
        self.collectors: dict[str, float] = {}
        self.collect_errors = 0
        self.outcomes: collections.Counter = collections.Counter()
        self.suspect_failures: list[str] = []
        self.failed: list[str] = []
        self.served: dict[str, dict] = {}
        self.read_shim_hits: collections.Counter = collections.Counter()
        self.start_ms = 0.0
        self.cprofile: cProfile.Profile | None = None

    def key(self) -> str:
        kind, nodeid = self.phase
        return f"{kind}:{nodeid}" if nodeid else kind

    def on_parse(self, frame, filename: str = "") -> None:
        if not self.active:
            return
        caller = f"{_rel(frame.f_code.co_filename)}::{frame.f_code.co_name}"
        self.parse_callers[caller] += 1
        self.parse_files[f"{caller} -> {_rel(filename) if filename else '<source string>'}"] += 1
        self.parse_by_phase[self.key()] += 1

    def on_audit(self, event: str, args: tuple) -> None:
        if not (self.active and event in SPAWN_EVENTS):
            return
        self.spawn_events[event] += 1
        self.spawn_by_phase[self.key()] += 1
        label = " ".join(str(a) for a in (args[1] if event == "subprocess.Popen" and len(args) > 1 else args[:1]))
        self.spawn_labels[self.key()][label[:90]] += 1
        self.spawn_callers[self.key()][_spawn_caller()] += 1


_session_parses = _ParseCounter()
_PROFILE = _Profile()
_profile_parses = _ParseCounter(_PROFILE.on_parse)


class _ServedLoader(importlib.abc.Loader):
    """trap: `__file__` stays the real tree path so `_REPO_ROOT` and cache paths resolve as in the tree."""

    def __init__(self, name: str, src: Path, real: Path) -> None:
        self.name, self.src, self.real = name, src, real

    def create_module(self, spec) -> None:
        return None

    def exec_module(self, module) -> None:
        began = time.process_time()
        source = self.src.read_bytes()
        tree = ast.parse(source, str(self.real))
        rewritten = self.real.name.startswith("test_")
        if rewritten:
            from _pytest.assertion.rewrite import rewrite_asserts

            rewrite_asserts(tree, source, str(self.real), _PROFILE.config)
        code = compile(tree, str(self.real), "exec", dont_inherit=True)
        _PROFILE.served[self.name] = {
            "served_from": "before-ref",
            "assertion_rewriting": rewritten,
            "serve_compile_ms": round((time.process_time() - began) * 1000.0, 1),
        }
        exec(code, module.__dict__)


class _ServedFinder(importlib.abc.MetaPathFinder):
    def __init__(self, manifest: dict) -> None:
        self.manifest = manifest

    def find_spec(self, fullname, path=None, target=None) -> importlib.machinery.ModuleSpec | None:
        entry = self.manifest.get(fullname)
        if entry is None:
            return None
        real = Path(entry["real"])
        loader = _ServedLoader(fullname, Path(entry["src"]), real)
        return importlib.util.spec_from_file_location(fullname, real, loader=loader)


def _install_before_leg() -> None:
    path = os.environ.get(BEFORE_ENV)
    if not path:
        return
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    loaded = sorted(n for n in manifest if n in sys.modules)
    if loaded:
        raise RuntimeError(f"before leg: modules imported before the finder was installed: {loaded}")
    sys.meta_path.insert(0, _ServedFinder(manifest))
    by_real = {entry["real"]: entry["src"] for entry in manifest.values()}
    real_read_text, real_read_bytes = pathlib.Path.read_text, pathlib.Path.read_bytes

    def read_text(self, *args, **kwargs) -> str:
        src = by_real.get(os.fspath(self))
        if src is None:
            return real_read_text(self, *args, **kwargs)
        _PROFILE.read_shim_hits[os.fspath(self)] += 1
        return real_read_text(Path(src), *args, **kwargs)

    def read_bytes(self) -> bytes:
        src = by_real.get(os.fspath(self))
        if src is None:
            return real_read_bytes(self)
        _PROFILE.read_shim_hits[os.fspath(self)] += 1
        return real_read_bytes(Path(src))

    pathlib.Path.read_text = read_text  # type: ignore[method-assign]
    pathlib.Path.read_bytes = read_bytes  # type: ignore[method-assign]


if _PROFILE.enabled:
    sys.addaudithook(_PROFILE.on_audit)
    _install_before_leg()


def pytest_configure(config) -> None:
    """Plugin hook: keeps the config for the served modules' assertion rewriting."""
    _PROFILE.config = config


def pytest_sessionstart(session) -> None:
    """Plugin hook: starts the `ast.parse` counters (and the profile and cProfile legs when their env vars are set)."""
    if os.environ.get(PARSE_COUNT_ENV):
        _session_parses.install()
    if _PROFILE.enabled:
        _PROFILE.start_ms = time.process_time() * 1000.0
        _PROFILE.active = True
        _profile_parses.install()
    if os.environ.get(CPROFILE_ENV):
        _PROFILE.cprofile = cProfile.Profile()
        _PROFILE.cprofile.enable()


@contextlib.contextmanager
def _phase(kind: str, nodeid: str = "") -> Iterator[None]:
    """Attributes the process time, parses and spawns inside the block to `(kind, nodeid)`."""
    previous = _PROFILE.phase
    _PROFILE.phase = (kind, nodeid)
    began = time.process_time()
    try:
        yield
    finally:
        _PROFILE.ms[(kind, nodeid)] += (time.process_time() - began) * 1000.0
        _PROFILE.phase = previous


@pytest.hookimpl(wrapper=True)
def pytest_collection(session) -> Generator:
    """Plugin hook wrapper: collection process time, conftest and test-module imports included."""
    with _phase("collection"):
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector) -> Generator:
    """Plugin hook wrapper: process time per collector (a module's import), nested inside collection."""
    began = time.process_time()
    report = yield
    _PROFILE.collectors[collector.nodeid or "<session>"] = (time.process_time() - began) * 1000.0
    return report


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item) -> Generator:
    """Plugin hook wrapper: attributes the setup phase to the test."""
    with _phase("setup", item.nodeid):
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item) -> Generator:
    """Plugin hook wrapper: attributes the call phase to the test."""
    with _phase("call", item.nodeid):
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem) -> Generator:
    """Plugin hook wrapper: attributes the teardown phase to the test."""
    with _phase("teardown", item.nodeid):
        return (yield)


def pytest_collectreport(report) -> None:
    """Plugin hook: counts collection errors (an import or attribute error in a served module)."""
    if report.failed:
        _PROFILE.collect_errors += 1


def pytest_runtest_logreport(report) -> None:
    """Plugin hook: tallies outcomes and flags a failure whose text is an import or attribute error."""
    if report.when == "call" or report.failed:
        _PROFILE.outcomes[f"{report.when}:{report.outcome}"] += 1
    if report.failed:
        _PROFILE.failed.append(f"{report.when}:{report.nodeid}")
        text = str(report.longrepr)
        if any(k in text for k in ("ImportError", "ModuleNotFoundError", "AttributeError")):
            _PROFILE.suspect_failures.append(report.nodeid)


def _top_functions(prof: cProfile.Profile, limit: int = 40) -> list[dict]:
    stats = pstats.Stats(prof)
    total = sum(v[2] for v in stats.stats.values()) or 1.0  # type: ignore[attr-defined]
    rows = sorted(stats.stats.items(), key=lambda kv: kv[1][2], reverse=True)[:limit]  # type: ignore[attr-defined]
    return [
        {
            "function": f"{_rel(fn)}:{line}({name})",
            "calls": v[1],
            "self_share_pct": round(100.0 * v[2] / total, 2),
        }
        for (fn, line, name), v in rows
    ]


def _profile_payload(exitstatus) -> dict:
    ms = _PROFILE.ms
    total = time.process_time() * 1000.0
    tests: dict[str, dict] = collections.defaultdict(dict)
    for (kind, nodeid), value in ms.items():
        if kind in ("setup", "call", "teardown"):
            tests[nodeid][f"{kind}_ms"] = round(value, 1)
    for nodeid, phases in tests.items():
        phases["total_ms"] = round(sum(phases.values()), 1)
        for kind in ("setup", "call", "teardown"):
            key = f"{kind}:{nodeid}"
            phases[f"{kind}_parses"] = _PROFILE.parse_by_phase.get(key, 0)
            phases[f"{kind}_spawns"] = _PROFILE.spawn_by_phase.get(key, 0)
    collection = ms.get(("collection", ""), 0.0)
    test_ms = sum(p["total_ms"] for p in tests.values())
    loaders = {}
    for name in GATE_MODULES.values():
        mod = sys.modules.get(name)
        loader = getattr(getattr(mod, "__spec__", None), "loader", None)
        loaders[name] = type(loader).__name__ if loader is not None else None
    shim_hits = sum(_PROFILE.read_shim_hits.values())
    served = {n: {**info, "read_shim_hits_all_modules": shim_hits} for n, info in _PROFILE.served.items()}
    spawning = sorted(
        (
            {
                "phase": key,
                "spawns": count,
                "labels": dict(_PROFILE.spawn_labels[key].most_common(3)),
                "callers": dict(_PROFILE.spawn_callers[key].most_common(5)),
            }
            for key, count in _PROFILE.spawn_by_phase.items()
        ),
        key=lambda r: -r["spawns"],
    )
    return {
        "exitstatus": int(exitstatus),
        "process_time_ms_at_finish": round(total, 1),
        "plugin_import_ms": round(_PROFILE.t_import * 1000.0, 1),
        "startup_ms": round(_PROFILE.start_ms, 1),
        "collection_ms": round(collection, 1),
        "collectors_ms_nested_in_collection": {
            k: round(v, 1) for k, v in sorted(_PROFILE.collectors.items(), key=lambda kv: -kv[1])[:8]
        },
        "tests_ms": round(test_ms, 1),
        "other_ms": round(total - _PROFILE.start_ms - collection - test_ms, 1),
        "tests": dict(sorted(tests.items(), key=lambda kv: -kv[1]["total_ms"])),
        "ast_parse_calls": _profile_parses.count,
        "ast_parse_by_phase": dict(_PROFILE.parse_by_phase.most_common()),
        "ast_parse_by_caller": dict(_PROFILE.parse_callers.most_common(30)),
        "ast_parse_by_caller_file": dict(_PROFILE.parse_files.most_common(80)),
        "ast_parse_by_class": _parse_classes(),
        "spawn_events": dict(_PROFILE.spawn_events),
        "spawns_by_phase": spawning,
        "collect_errors": _PROFILE.collect_errors,
        "outcomes": dict(_PROFILE.outcomes),
        "suspect_failures": _PROFILE.suspect_failures,
        "failed": _PROFILE.failed,
        "gate_module_loaders": loaders,
        "served": served,
    }


def pytest_sessionfinish(session, exitstatus) -> None:
    """Plugin hook: writes the `ast.parse` count, the profile JSON and the cProfile function ranking named by the env vars."""
    if _PROFILE.cprofile is not None:
        _PROFILE.cprofile.disable()
        Path(os.environ[CPROFILE_ENV]).write_text(json.dumps(_top_functions(_PROFILE.cprofile)), encoding="utf-8")
    path = os.environ.get(PARSE_COUNT_ENV)
    if path:
        Path(path).write_text(str(_session_parses.count), encoding="utf-8")
    profile_path = os.environ.get(PROFILE_ENV)
    if profile_path:
        _PROFILE.active = False
        Path(profile_path).write_text(json.dumps(_profile_payload(exitstatus)), encoding="utf-8")


def _timed(fn) -> tuple:
    """`(result, process_time_ms, spawns, ast_parse_calls)` of one call."""
    import pytest

    from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed

    parses = _ParseCounter()
    parses.install()
    start = time.process_time()
    try:
        with _count_spawns_attributed(pytest.MonkeyPatch()) as spawned:
            result = fn()
    finally:
        elapsed = time.process_time() - start
        parses.remove()
    return result, elapsed * 1000.0, len(spawned), parses.count


def _copy_scoped_sources(gate_mod, dest: Path) -> tuple[Path, ...]:
    ignore = shutil.ignore_patterns("tests", "test_*", "__pycache__", "*.pyc")
    for root in gate_mod._GATE_SCOPE_ROOTS:
        shutil.copytree(gate_mod._REPO_ROOT / root, dest / root, ignore=ignore)
    return (dest,)


def _incremental_fn(gate: str) -> Callable:
    if gate == "budgeted":
        from coordinator_core.tests._amp_corpus_incremental import corpus_incremental

        return corpus_incremental
    from coordinator_core.tests._amp_scan_incremental import scan_incremental

    return scan_incremental


def _measure_uncached(gate: str, mod, rec: dict) -> None:
    roots = tuple(mod._REPO_ROOT / r for r in mod._GATE_SCOPE_ROOTS)
    if gate == "budgeted":
        thunk = mod._build_corpus_uncached
    else:
        thunk = lambda: mod.find_unbatched_per_item_spawns(roots)  # noqa: E731
    _, ms, spawns, parses = _timed(thunk)
    rec.update(first_call_ms=round(ms, 1), spawns=spawns, ast_parse_calls=parses)


def _measure_incremental(gate: str, axis: str, mod, state: Path, rec: dict) -> None:
    from coordinator_core.benchmarks.process_time import in_process_time_ms

    inc = _incremental_fn(gate)
    roots = tuple(mod._REPO_ROOT / r for r in mod._GATE_SCOPE_ROOTS)
    cache = state / "cache"
    step = lambda: inc(roots, cache)  # noqa: E731
    if axis == "warm-one-edit":
        roots = _copy_scoped_sources(mod, state / "tree")
        cache = state / "cache-edit"
        target = state / "tree" / EDIT_TARGET
        original = target.read_bytes()
        variants = (original + b"\n# edit-a\n", original + b"\n# edit-bb\n")
        inc(roots, cache)
        flip = {"n": 0}

        def step() -> tuple:
            flip["n"] ^= 1
            target.write_bytes(variants[flip["n"]])
            return inc(roots, cache)

    (_, stats), ms, spawns, parses = _timed(step)
    rec.update(
        first_call_ms=round(ms, 1),
        spawns=spawns,
        ast_parse_calls=parses,
        tree_hit=stats.tree_hit,
        summarised=len(stats.summarised),
        reanalysed=len(stats.reanalysed),
        files_parsed=len(stats.parsed),
    )
    if axis != "cold":
        steady, _, steady_spawns, _ = _timed(lambda: in_process_time_ms(step))
        rec.update(steady_ms=steady["process_time_ms"], spawns=spawns + steady_spawns)


def _worker(gate: str, impl: str, axis: str, state: Path) -> int:
    rec = {"gate": gate, "impl": impl, "axis": axis, "status": "ok"}
    begin = time.process_time()
    mod = importlib.import_module(GATE_MODULES[gate])
    rec["import_ms"] = round((time.process_time() - begin) * 1000.0, 1)
    try:
        if impl == "uncached":
            _measure_uncached(gate, mod, rec)
        else:
            _measure_incremental(gate, axis, mod, state, rec)
    except NotImplementedError as exc:
        rec.update(status="not_implemented", detail=str(exc))
    except Exception as exc:
        rec.update(status="error", detail=f"{type(exc).__name__}: {exc}")
    rec["process_cpu_ms_total"] = round(time.process_time() * 1000.0, 1)
    print(json.dumps(rec))
    return 0


def _run_worker(gate: str, impl: str, axis: str, state: Path) -> dict:
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job

    argv = [sys.executable, str(Path(__file__).resolve()), "--worker", gate, impl, axis, str(state)]
    proc, close = spawn_in_capped_job(
        argv,
        popen_kwargs={
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "cwd": str(_REPO),
        },
        job_memory_limit_bytes=MEMORY_CAP_BYTES,
        background=True,
    )
    try:
        out, err = proc.communicate(timeout=WORKER_TIMEOUT_S)
        tree_cpu_s = close.tree_cpu_s()
    except subprocess.TimeoutExpired:
        return {"gate": gate, "impl": impl, "axis": axis, "status": "error", "detail": "timeout"}
    finally:
        close()
    lines = [ln for ln in out.splitlines() if ln.startswith("{")]
    if proc.returncode != 0 or not lines:
        detail = f"rc={proc.returncode} {err.strip()[-300:]}"
        return {"gate": gate, "impl": impl, "axis": axis, "status": "error", "detail": detail}
    rec = json.loads(lines[-1])
    if tree_cpu_s is not None:
        rec["tree_cpu_ms"] = round(tree_cpu_s * 1000.0, 1)
    return rec


def _verdict(rec: dict) -> str:
    if rec["impl"] != "incremental" or rec["status"] != "ok" or rec["axis"] == "cold":
        return "n/a"
    within = (
        rec.get("first_call_ms", BAR_MS) < BAR_MS and rec.get("steady_ms", BAR_MS) < BAR_MS and rec["spawns"] == 0
    )
    return "PASS" if within else "FAIL"


def _run_matrix(gates: tuple[str, ...], work: Path) -> list[dict]:
    records = []
    for gate, impl, axes in PLAN:
        if gate not in gates:
            continue
        state = work / f"{gate}-{impl}"
        state.mkdir()
        for axis in axes:
            rec = _run_worker(gate, impl, axis, state)
            rec["verdict"] = _verdict(rec)
            records.append(rec)
            if axis == "cold" and rec["status"] != "ok":
                break
    return records


def _git(*args: str) -> subprocess.CompletedProcess:
    from coordinator_core.git.run import run_git

    proc = run_git(["-C", str(_REPO), *args], binary=True)
    return subprocess.CompletedProcess(
        ["git", *args], proc.returncode, proc.stdout_bytes, proc.stderr.encode("utf-8", errors="replace")
    )


def _analyzer_digest() -> str:
    """Digest of the on-disk analyzer and gate sources; a move between two reads means a peer edited one."""
    h = hashlib.sha1()
    for rel in DIGEST_SOURCES:
        h.update(rel.encode() + b"\0")
        try:
            h.update((_REPO / rel).read_bytes())
        except OSError:
            h.update(b"<missing>")
    return h.hexdigest()


def _served_manifest(ref: str, work: Path) -> dict:
    listed = _git("diff", "--name-only", ref, LANDED_REF)
    if listed.returncode != 0:
        raise RuntimeError(f"git diff --name-only {ref} {LANDED_REF} failed: {listed.stderr.decode()[-300:]}")
    src_dir = work / "before-src"
    src_dir.mkdir()
    manifest = {}
    for rel in listed.stdout.decode().splitlines():
        leaf = rel[len(TESTS_PKG):]
        if not (rel.startswith(TESTS_PKG) and rel.endswith(".py") and "/" not in leaf):
            continue
        shown = _git("show", f"{ref}:{rel}")
        if shown.returncode != 0:
            continue
        src = src_dir / leaf
        src.write_bytes(shown.stdout)
        manifest[f"coordinator_core.tests.{leaf[:-3]}"] = {"src": str(src), "real": str(_REPO / rel)}
    for name in GATE_MODULES.values():
        if name not in manifest:
            raise RuntimeError(f"before leg: {name} is not in the served set for {ref}..{LANDED_REF}")
    return manifest


def _pytest_once(target: str, work: Path, tag: str, cache_dir: Path | None, extra_env: dict) -> tuple[dict, dict | None]:
    """One whole fresh `python -m pytest` process: `(record, plugin profile payload or None)`."""
    from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time
    from coordinator_core.testing.nested_session_guard import guarded_child_env

    count_file = work / f"parses-{tag}.txt"
    profile_file = work / f"profile-{tag}.json"
    env = {**guarded_child_env(os.environ, _REPO), PARSE_COUNT_ENV: str(count_file), **extra_env}
    if extra_env:
        env[PROFILE_ENV] = str(profile_file)
    out_path = work / f"pytest-{tag}.out"
    cache_opt = ["-o", f"cache_dir={cache_dir}"] if cache_dir is not None else []
    result = single_invocation_tree_process_time(
        [sys.executable, "-m", "pytest", "-p", PLUGIN, "-q", *cache_opt, target],
        env=env,
        cwd=str(_REPO),
        stdout_path=str(out_path),
        stderr_path=str(out_path) + ".err",
    )
    parses = count_file.read_text(encoding="utf-8") if count_file.exists() else None
    payload = json.loads(profile_file.read_text(encoding="utf-8")) if profile_file.exists() else None
    rec = {
        "target": target,
        "process_time_ms": round(result["process_time_ms"], 1),
        "spawns": result["procs"] - 1,
        "rc": result["rc"],
        "ast_parse_calls": None if parses is None else int(parses),
    }
    return rec, payload


def _check_leg(leg: str, target: str, rec: dict, payload: dict | None, manifest: dict | None) -> None:
    """A leg that errored at collection or on an import or attribute error prints no figure."""
    if payload is None:
        raise RuntimeError(f"{leg} leg: {target}: the plugin wrote no profile (rc={rec['rc']})")
    problems = []
    if rec["rc"] not in (0, 1):
        problems.append(f"rc={rec['rc']}")
    if payload["collect_errors"]:
        problems.append(f"{payload['collect_errors']} collection error(s)")
    if payload["suspect_failures"]:
        problems.append(f"import/attribute failures in {payload['suspect_failures'][:3]}")
    if manifest is not None:
        missing = [n for n in GATE_MODULES.values() if Path(target).stem == n.rsplit(".", 1)[-1] and n not in payload["served"]]
        if missing:
            problems.append(f"served modules never loaded from the ref: {missing}")
    if problems:
        raise RuntimeError(f"{leg} leg: {target}: " + "; ".join(problems))


def _measured(leg: str, target: str, work: Path, tag: str, cache_dir: Path, extra_env: dict, manifest: dict | None) -> tuple:
    """One measured run, discarded and re-run (twice at most) when the analyzer digest moved during it."""
    for attempt in range(3):
        before = _analyzer_digest()
        rec, payload = _pytest_once(target, work, f"{tag}-{attempt}", cache_dir, extra_env)
        if _analyzer_digest() == before:
            _check_leg(leg, target, rec, payload, manifest)
            return rec, payload, attempt
    raise RuntimeError(f"{leg} leg: {target}: the analyzer digest moved during every attempt; a peer is editing it")


def _run_legs(targets: list[str], repeat: int, work: Path, profile: bool, before_ref: str | None) -> list[dict]:
    legs: list[tuple[str, dict, dict | None]] = [("head", {PROFILE_ENV: "1"}, None)]
    if before_ref:
        manifest = _served_manifest(before_ref, work)
        manifest_file = work / "before-manifest.json"
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        legs.append(("before", {PROFILE_ENV: "1", BEFORE_ENV: str(manifest_file)}, manifest))
    records = []
    for leg, extra_env, manifest in legs:
        cache_dir = work / f"pytest-cache-{leg}"
        for target in targets:
            _measured(leg, target, work, f"{leg}-populate-{len(records)}", cache_dir, extra_env, manifest)
            for run in range(repeat):
                rec, payload, attempt = _measured(
                    leg, target, work, f"{leg}-{len(records)}", cache_dir, extra_env, manifest
                )
                rec.update(leg=leg, run=run + 1, digest_reruns=attempt, before_ref=before_ref if manifest else None)
                rec["gate_module_loaders"] = payload["gate_module_loaders"]
                rec["outcomes"] = payload["outcomes"]
                rec["failed"] = payload["failed"]
                if manifest is not None:
                    rec["served"] = payload["served"]
                    rec["served_modules_available"] = sorted(manifest)
                if profile:
                    rec["profile"] = payload
                records.append(rec)
    return records


def _run_cprofile(targets: list[str], work: Path) -> list[dict]:
    """One separate cProfile run per target: function names and self-time shares only, never a time figure."""
    records = []
    for target in targets:
        cprofile_file = work / f"cprofile-{len(records)}.json"
        extra_env = {PROFILE_ENV: "1", CPROFILE_ENV: str(cprofile_file)}
        _, payload, attempt = _measured(
            "head", target, work, f"cprofile-{len(records)}", work / "pytest-cache-head", extra_env, None
        )
        records.append(
            {
                "target": target,
                "leg": "head-cprofile",
                "note": "shares of cProfile self time; the time is inflated and is not a figure",
                "ast_parse_calls": payload["ast_parse_calls"],
                "digest_reruns": attempt,
                "top_functions": json.loads(cprofile_file.read_text(encoding="utf-8")),
            }
        )
    return records


def _run_pytest_process(
    targets: list[str], repeat: int, work: Path, profile: bool = False, before_ref: str | None = None
) -> list[dict]:
    if profile or before_ref:
        records = _run_legs(targets, repeat, work, profile, before_ref)
        if profile:
            records += _run_cprofile(targets, work)
        return records
    records = []
    for target in targets:
        for run in range(repeat):
            rec, _ = _pytest_once(target, work, str(len(records)), None, {})
            rec["run"] = run + 1
            records.append(rec)
    return records


def _print_table(records: list[dict]) -> None:
    cols = ("gate", "impl", "axis", "status", "first_call_ms", "steady_ms", "spawns")
    cols += ("ast_parse_calls", "files_parsed", "reanalysed", "verdict")
    print(" | ".join(cols))
    for rec in records:
        print(" | ".join(str(rec.get(c, "-")) for c in cols))
    print("uncached rows carry no persisted state: warm-unchanged and warm-one-edit cost the same as cold.")


def _print_profile(rec: dict) -> None:
    for fn in rec.get("top_functions", [])[:15]:
        print(f"  {fn['self_share_pct']:6.2f}%  {fn['calls']:>8}  {fn['function']}")
    prof = rec.get("profile")
    if prof is None:
        return
    parts = ("plugin_import_ms", "startup_ms", "collection_ms", "tests_ms", "other_ms", "process_time_ms_at_finish")
    print("  " + " ".join(f"{p}={prof[p]}" for p in parts))
    for name, ms in prof["collectors_ms_nested_in_collection"].items():
        print(f"  collector {ms:8.1f}ms {name}")
    for nodeid, t in list(prof["tests"].items())[:10]:
        print(f"  test {t['total_ms']:8.1f}ms parses={sum(t[k] for k in t if k.endswith('_parses'))} {nodeid}")
    for cls, callers in prof.get("ast_parse_by_class", {}).items():
        print(f"  parse class {cls}: {sum(callers.values())} {callers}")
    for caller, n in list(prof["ast_parse_by_caller"].items())[:10]:
        print(f"  parse {n:>6} {caller}")
    for row in prof["spawns_by_phase"][:10]:
        print(f"  spawn {row['spawns']:>4} {row['phase']} callers={row['callers']} {row['labels']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--gate", choices=("budgeted", "per-item", "all"), default="all")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--pytest-process", nargs="*", metavar="FILE", default=None)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--profile", action="store_true", help="with --pytest-process: attribute the whole process")
    ap.add_argument("--before-ref", metavar="REF", help="with --pytest-process: also measure the gates served from REF")
    ap.add_argument("--worker", nargs=4, metavar=("GATE", "IMPL", "AXIS", "STATE"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if (args.profile or args.before_ref) and args.pytest_process is None:
        ap.error("--profile and --before-ref need --pytest-process")
    if args.worker:
        gate, impl, axis, state = args.worker
        return _worker(gate, impl, axis, Path(state))

    work = mkdtemp_for_clone(_REPO, prefix="amp-")
    try:
        if args.pytest_process is not None:
            targets = args.pytest_process or [
                "coordinator_core/tests/test_no_uncounted_spawn_on_budgeted_path.py",
                "coordinator_core/tests/test_no_unbatched_per_item_git_spawn.py",
            ]
            records = _run_pytest_process(targets, args.repeat, work, args.profile, args.before_ref)
        else:
            gates = tuple(GATE_MODULES) if args.gate == "all" else (args.gate,)
            records = _run_matrix(gates, work)
    finally:
        rmtree_or_raise(work, label="amp-corpus-setup")
    if args.json:
        print(json.dumps(records, indent=2))
    elif args.pytest_process is None:
        _print_table(records)
    else:
        for rec in records:
            print({k: v for k, v in rec.items() if k not in ("profile", "top_functions")})
            _print_profile(rec)
    failed = any(r.get("status") == "error" or r.get("verdict") == "FAIL" or r.get("rc") not in (None, 0) for r in records)
    return 1 if failed else 0


if __name__ == "__main__":
    if "--worker" not in sys.argv:  # a self-spawned child inherits the declaration
        from coordinator_core.benchmarks import declare_benchmark_origin

        declare_benchmark_origin()
    sys.exit(main())
