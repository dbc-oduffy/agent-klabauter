"""Real-entry-point proof that a non-hook route with no reachable engine says what did not run, and the raw-exception ratchet.

Subprocess cases run the real CLI scripts from a copied tree with no enclosing engine, an empty HOME and an empty
settings home, at their default arguments. The scan walks the AST of non-test Python under coordinator/bin,
coordinator/lib, coordinator/scripts and bin and fails on an engine-failure handler that formats the caught exception.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_BIN = _REPO / "coordinator" / "bin"
_LIB_SRC = _REPO / "coordinator" / "lib"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_engine_failure():
    spec = importlib.util.spec_from_file_location("engine_failure_routes_ef", _BIN / "lib" / "engine_failure.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EF = _load_engine_failure()

_STRIP_ENV_PREFIXES = ("PYTEST_", "COORDINATOR", "CLAUDE", "AGENT-KLABAUTER", "PYTHON", "_COORDINATOR")


def _env(home: Path, settings: Path, **extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP_ENV_PREFIXES)}
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "COORDINATOR_SETTINGS_HOME": str(settings),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    env.update(extra)
    return env


def _run(argv: list, env: dict, cwd: Path) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, *argv],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        creationflags=_NO_WINDOW,
    )


@pytest.fixture(scope="module")
def bare_tree(tmp_path_factory) -> Path:
    """coordinator/bin and coordinator/lib copied beside each other under a folder with no engine above it."""
    root = tmp_path_factory.mktemp("bare-tree")
    named = shutil.ignore_patterns("tests", "__pycache__", "*.pyc")

    def skip_special(directory, names):
        skipped = set(named(directory, names))
        for name in names:
            path = Path(directory) / name
            if not path.is_symlink() and not path.is_dir() and not path.is_file():
                skipped.add(name)
        return skipped

    shutil.copytree(_BIN, root / "bin", ignore=skip_special)
    (root / "lib").mkdir()
    for src in _LIB_SRC.glob("*.py"):
        shutil.copy2(src, root / "lib" / src.name)
    (root / "cwd").mkdir()
    return root


_CASES = [
    ("coordinator-invoke", "bin/coordinator-invoke.py", ["ping"], 2, True),
    ("baseline-export", "bin/baseline-export.py", [], 3, False),
    ("ceremony-run", "bin/ceremony-run.py", [], 1, True),
    ("pm-turns", "bin/pm-turns.py", ["window"], 3, True),
    ("record-superseding-review", "bin/record-superseding-review.py", [], 2, True),
    ("sweep-c4-aggregate-chain-loe", "bin/aggregate-chain-loe.py", [], 1, True),
    ("sweep-c5-gem-triage-turn-intent", "bin/gem-triage-turn-intent.py", [], 2, True),
    ("sweep-c6-verify-coverage", "bin/verify-coverage.py", [], 3, True),
    ("sweep-c8-cruft-sweep", "bin/cruft-sweep.py", [], 1, True),
    ("sweep-c9-derive-session-hierarchy", "bin/derive-session-hierarchy.py", [], 1, True),
    ("sweep-c10-detect-hardware", "lib/detect-hardware.py", [], 1, True),
    ("uncaught-bootstrap-day-coverage-sweep", "bin/day-coverage-sweep.py", [], 1, True),
    ("uncaught-bootstrap-query-goals", "bin/query-goals.py", [], 1, True),
    ("coordinator-tasks-mirror", "bin/coordinator-tasks-mirror.py", ["init", "route-proof"], 1, True),
]

_RAW_FRAGMENTS = (
    "Traceback",
    "every rung missed",
    "_EngineRootError",
    "RuntimeError",
    "AGENT_KLABAUTER_ROOT resolution failed",
    "engine unavailable:",
    "ENGINE UNREACHABLE",
)


def assert_four_parts(text: str, *, tool_hint: str) -> list:
    """The message names what did not run, the cause, the effect on the work, the action and the log; no raw detail."""
    lines = text.strip().splitlines()
    assert len(lines) == 4, text
    what, effect, action, detail = lines
    assert what.startswith(EF.MARKER), what
    assert tool_hint in what and "did not run" in what, what
    assert "because the coordinator engine was not found" in what, what
    assert effect == "The work did not run.", effect
    assert "agent-klabauter install" in action, action
    assert detail == "Detail: " + EF.LOG_NAME, detail
    for fragment in _RAW_FRAGMENTS:
        assert fragment not in text, (fragment, text)
    return lines


@pytest.mark.parametrize("case_id,script,argv,exit_code,empty_stdout", _CASES, ids=[c[0] for c in _CASES])
def test_route_with_no_engine_states_the_four_parts(
    case_id, script, argv, exit_code, empty_stdout, bare_tree, tmp_path
):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    home.mkdir()
    settings.mkdir()

    proc = _run([str(bare_tree / script), *argv], _env(home, settings), bare_tree / "cwd")

    assert proc.returncode == exit_code, (proc.returncode, proc.stderr)
    assert_four_parts(proc.stderr, tool_hint=Path(script).stem)
    if empty_stdout:
        assert proc.stdout == ""
    log = (settings / "state" / "engine-unreachable.log").read_text(encoding="utf-8")
    rows = [row for row in log.splitlines() if "\ttool=" + Path(script).stem in row]
    assert len(rows) == 1, log
    assert "cause=not_found" in rows[0]
    assert "every rung missed" in rows[0] and "Traceback" in rows[0]


def test_baseline_export_keeps_its_json_keys_and_carries_the_message(bare_tree, tmp_path):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    home.mkdir()
    settings.mkdir()

    proc = _run([str(bare_tree / "bin" / "baseline-export.py"), "--sha", "abc123"], _env(home, settings), bare_tree / "cwd")

    assert proc.returncode == 3
    body = json.loads(proc.stdout)
    assert list(body) == ["baseline_export"]
    record = body["baseline_export"]
    assert set(record) == {"sha", "export", "why", "runner_exit", "removed"}
    assert record["sha"] == "abc123" and record["export"] == "failed"
    assert record["runner_exit"] is None and record["removed"] is True
    assert record["why"].split() == proc.stderr.split()
    assert_four_parts(proc.stderr, tool_hint="baseline-export")
    assert "The work did not run." in record["why"]
    assert record["why"].endswith("Detail: " + EF.LOG_NAME)


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


@pytest.fixture(scope="module")
def stamped_engine(tmp_path_factory) -> Path:
    """A hard-linked copy of coordinator_core carrying its own build stamp, so the warm client treats it as an engine."""
    dest = tmp_path_factory.mktemp("stamped-engine")
    shutil.copytree(
        _REPO / "coordinator_core",
        dest / "coordinator_core",
        ignore=shutil.ignore_patterns("tests", ".pytest_cache", "__pycache__"),
        copy_function=_link_or_copy,
    )
    shutil.copy2(_REPO / "pyproject.toml", dest / "pyproject.toml")
    stamp = dest / "coordinator_core" / "_engine_stamp"
    stamp.unlink(missing_ok=True)
    stamp.write_text("sha:engine-failure-routes\n", encoding="utf-8")
    head = dest / "coordinator_core" / "_engine_source_head"
    head.unlink(missing_ok=True)
    head.write_text("engine-failure-routes\n", encoding="utf-8")
    return dest


def test_warm_miss_runs_cold_with_one_plain_warning(stamped_engine, tmp_path):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    home.mkdir()
    settings.mkdir()
    runtime_base = Path(tempfile.mkdtemp(prefix="efr", dir="/tmp" if os.name == "posix" else None))
    paths = [str(stamped_engine)]
    try:
        import yaml

        paths.append(str(Path(yaml.__file__).resolve().parents[1]))
    except ImportError:
        pass
    env = _env(
        home,
        settings,
        COORDINATOR_WARM="1",
        COORDINATOR_WARM_SERVER_AUTOSTART="0",
        COORDINATOR_WARM_BOOT_WAIT_SECS="0",
        COORDINATOR_WARM_RUNTIME_BASE=str(runtime_base),
        PYTHONPATH=os.pathsep.join(paths),
    )
    try:
        proc = _run(["-m", "coordinator_core.invoke", "ping"], env, stamped_engine)
    finally:
        shutil.rmtree(runtime_base, ignore_errors=True)

    assert proc.returncode == 0, proc.stderr
    reply = json.loads(proc.stdout)
    assert reply["result"]["ok"] is True and "error" not in reply
    assert proc.stderr.count(EF.MARKER) == 1, proc.stderr
    notice = [ln for ln in proc.stderr.splitlines() if ln.startswith("[warm-client]")]
    assert len(notice) == 1, proc.stderr
    assert "ping ran by the slower route" in notice[0]
    assert "The work still runs here, slower." in proc.stderr
    assert "Detail: " + EF.LOG_NAME in proc.stderr
    for fragment in ("ENGINE UNREACHABLE", "defect", "Traceback", "SocketPathTooLongError"):
        assert fragment not in proc.stderr, (fragment, proc.stderr)
    log = (settings / "state" / "engine-unreachable.log").read_text(encoding="utf-8")
    assert "tool=ping\tcause=ran_slower" in log


_DISPATCH_DRIVER = """
import importlib.util, sys
bin_dir, kind = sys.argv[1], sys.argv[2]
sys.path.insert(0, bin_dir)
import lib
import cc_invoke

def _route(op, params, repo_root, fallback):
    if kind == "timeout":
        raise cc_invoke._timeout_error(op, 5)
    raise RuntimeError("op error: code=-32000 message='stub 9Z not found in tracker'")

cc_invoke.ensure_engine_on_path = lambda *_a, **_k: None
cc_invoke.route = _route
spec = importlib.util.spec_from_file_location("atsmod", bin_dir + "/advance-tracker-status.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
sys.exit(mod.main(["--tracker-path", "t.md", "--stub-ids", "9Z", "--to-status", "done", "."]))
"""


def _run_dispatch_driver(kind: str, bare_tree: Path, tmp_path: Path) -> "tuple[subprocess.CompletedProcess[str], Path]":
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    home.mkdir()
    settings.mkdir()
    proc = _run(["-c", _DISPATCH_DRIVER, str(bare_tree / "bin"), kind], _env(home, settings), bare_tree / "cwd")
    return proc, settings


def test_an_op_error_through_a_dispatch_cli_keeps_the_ops_own_text(bare_tree, tmp_path):
    proc, settings = _run_dispatch_driver("op-error", bare_tree, tmp_path)

    assert proc.returncode == 3, proc.stderr
    assert proc.stdout == ""
    assert "tracker.advance_status failed (transport error)" in proc.stderr
    assert "stub 9Z not found in tracker" in proc.stderr
    assert EF.MARKER not in proc.stderr and "did not run" not in proc.stderr, proc.stderr
    assert not (settings / "state" / "engine-unreachable.log").exists()


def test_a_dispatch_timeout_says_the_work_may_have_completed_never_did_not_run(bare_tree, tmp_path):
    proc, settings = _run_dispatch_driver("timeout", bare_tree, tmp_path)

    assert proc.returncode == 3, proc.stderr
    assert proc.stdout == ""
    assert "did not answer in time" in proc.stderr, proc.stderr
    assert "The work may have completed." in proc.stderr, proc.stderr
    assert "did not run" not in proc.stderr and "The work did not run." not in proc.stderr, proc.stderr
    assert "Detail: " + EF.LOG_NAME in proc.stderr
    log = (settings / "state" / "engine-unreachable.log").read_text(encoding="utf-8")
    assert "cause=timed_out" in log


_OP_IMPORT_DRIVER = """
import importlib.util, sys, types
bin_dir = sys.argv[1]
sys.path.insert(0, bin_dir)
import lib
import cc_invoke

cc_invoke.require_dispatch_engine_on_path = lambda *_a, **_k: None
core = types.ModuleType("coordinator_core")
entry = types.ModuleType("coordinator_core.cli_entry")

def run_op_main(op, argv):
    raise ImportError("No module named 'op_private_dep'", name="op_private_dep")

entry.run_op_main = run_op_main
core.cli_entry = entry
sys.modules["coordinator_core"] = core
sys.modules["coordinator_core.cli_entry"] = entry
spec = importlib.util.spec_from_file_location("rsrmod", bin_dir + "/record-superseding-review.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
sys.exit(mod.main(["--plan", "p", "--session-id", "s", "--base", "a", "--head", "b"]))
"""


def test_an_import_error_from_the_op_run_of_a_writing_cli_never_says_did_not_run(bare_tree, tmp_path):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    home.mkdir()
    settings.mkdir()
    proc = _run(["-c", _OP_IMPORT_DRIVER, str(bare_tree / "bin")], _env(home, settings), bare_tree / "cwd")

    assert proc.returncode != 0
    assert EF.MARKER not in proc.stderr, proc.stderr
    assert "did not run" not in proc.stderr and "The work did not run." not in proc.stderr, proc.stderr
    assert not (settings / "state" / "engine-unreachable.log").exists()


_SCAN_DIRS = ("coordinator/bin", "coordinator/lib", "coordinator/scripts", "bin")
_ENGINE_ERRORS = frozenset(
    {
        "RuntimeError",
        "ImportError",
        "ModuleNotFoundError",
        "_EngineRootError",
        "_EngineRouteError",
        "EngineUnreachableError",
        "EngineUnresolved",
        "EngineUnavailable",
        "AgentKlabauterResolutionError",
        "_AgentKlabauterUnresolvable",
        "StaleEngineImportError",
        "ProvenanceDivergenceError",
    }
)
_IMPORT_ERRORS = frozenset({"ImportError", "ModuleNotFoundError"})
_RESOLVER = re.compile(
    r"(resolve_(agent-klabauter|engine)_root|require_\w*engine_on_path|ensure_\w*(engine|agent-klabauter)\w*on_path"
    r"|_prepare_agent_klabauter_root|bootstrap_engine)"
)
_PASSTHROUGH = frozenset({"isinstance", "issubclass", "type", "getattr", "hasattr", "id", "classify", "is_timeout_error", "is_engine_failure"})
_SAFE_ATTRS = frozenset({"cause", "searched", "__cause__", "__traceback__", "__class__"})


def _name_of(node) -> "str | None":
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _handler_names(handler: ast.ExceptHandler) -> list:
    if handler.type is None:
        return []
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return [n for n in (_name_of(x) for x in nodes) if n]


def _is_coordinator_core_import(node) -> bool:
    if isinstance(node, ast.Import):
        return any(a.name.split(".")[0] == "coordinator_core" for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] == "coordinator_core" and not node.level
    return False


def _helper_functions(tree: ast.AST) -> frozenset:
    """Functions defined in the file whose body renders through `message`: a call to them is the helper."""
    found = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for call in ast.walk(fn):
                if isinstance(call, ast.Call) and _name_of(call.func) in ("message", "engine_message"):
                    found.add(fn.name)
                    break
    return frozenset(found)


def _parents(root: ast.AST) -> dict:
    out = {}
    for node in ast.walk(root):
        for child in ast.iter_child_nodes(node):
            out[child] = node
    return out


def _resolves_engine(stmts, names_import_error: bool) -> bool:
    """True when the statements call an engine-root resolver or import coordinator_core (nested only for ImportError arms)."""
    for stmt in stmts:
        if _is_coordinator_core_import(stmt):
            return True
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                called = _name_of(node.func)
                if called and _RESOLVER.search(called):
                    return True
            elif names_import_error and _is_coordinator_core_import(node):
                return True
    return False


def _engine_functions(tree: ast.AST) -> dict:
    """Same-file functions whose own body resolves or imports the engine, by name."""
    found = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.setdefault(fn.name, fn)
    return found


def _is_engine_failure_handler(try_node: ast.Try, handler: ast.ExceptHandler, functions: dict) -> bool:
    names = _handler_names(handler)
    if not any(n in _ENGINE_ERRORS for n in names):
        return False
    names_import_error = any(n in _IMPORT_ERRORS for n in names)
    if _resolves_engine(try_node.body, names_import_error):
        return True
    for stmt in try_node.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                target = functions.get(node.func.id)
                if target is not None and _resolves_engine(target.body, names_import_error):
                    return True
    return False


def _calls_helper(nodes, helpers: frozenset) -> bool:
    for stmt in nodes:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and (_name_of(node.func) in ("message", "engine_message") or _name_of(node.func) in helpers):
                return True
    return False


def _raw_use(name_node: ast.Name, parents: dict, handler: ast.ExceptHandler, helpers: frozenset) -> bool:
    """True when this load of the caught exception formats it into output."""
    cursor = name_node
    while cursor is not handler:
        if isinstance(cursor, ast.Raise):
            return False
        cursor = parents[cursor]
    parent = parents[name_node]
    if isinstance(parent, ast.keyword):
        parent = parents[parent]
    if isinstance(parent, ast.Call) and parent.func is not name_node:
        callee = _name_of(parent.func)
        if callee in ("message", "engine_message") or callee in helpers or callee in _PASSTHROUGH:
            return False
        if callee in ("str", "repr"):
            outer = parents.get(parent)
            outer_callee = _name_of(outer.func) if isinstance(outer, ast.Call) else None
            return not (outer_callee in ("message", "engine_message") or outer_callee in helpers)
        return True
    if isinstance(parent, ast.Attribute):
        return parent.attr not in _SAFE_ATTRS
    return isinstance(parent, (ast.FormattedValue, ast.JoinedStr, ast.BinOp))


def _separate_branch(use: ast.AST, parents: dict, handler: ast.ExceptHandler, helpers: frozenset) -> bool:
    """True when the use sits in an if-branch that never calls the helper while the other branch does."""
    cursor = use
    while cursor is not handler:
        parent = parents[cursor]
        if isinstance(parent, ast.If):
            in_body = cursor in parent.body
            mine, other = (parent.body, parent.orelse) if in_body else (parent.orelse, parent.body)
            if cursor in parent.body or cursor in parent.orelse:
                if _calls_helper(other, helpers) and not _calls_helper(mine, helpers):
                    return True
        cursor = parent
    return False


def scan_source(source: str, filename: str = "<scan>") -> list:
    """Line numbers of engine-failure handlers that format the caught exception into output."""
    tree = ast.parse(source, filename=filename)
    helpers = _helper_functions(tree)
    parents = _parents(tree)
    functions = _engine_functions(tree)
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        for handler in node.handlers:
            if not handler.name or not _is_engine_failure_handler(node, handler, functions):
                continue
            for use in ast.walk(handler):
                if (
                    isinstance(use, ast.Name)
                    and use.id == handler.name
                    and isinstance(use.ctx, ast.Load)
                    and _raw_use(use, parents, handler, helpers)
                    and not _separate_branch(use, parents, handler, helpers)
                ):
                    hits.append(use.lineno)
    return sorted(set(hits))


def _scan_files() -> list:
    files = []
    for rel in _SCAN_DIRS:
        for path in sorted((_REPO / rel).rglob("*.py")):
            parts = path.relative_to(_REPO).parts
            if "tests" in parts or "__pycache__" in parts:
                continue
            if path.name.startswith("test_") or path.name == "conftest.py" or path.name == "hook-run.py":
                continue
            files.append(path)
    return files


def scan_repo() -> list:
    found = []
    for path in _scan_files():
        for line in scan_source(path.read_text(encoding="utf-8"), str(path)):
            found.append("%s:%d" % (path.relative_to(_REPO).as_posix(), line))
    return found


_PLANTED_RAW_IMPORT = '''
import sys

def main():
    try:
        from coordinator_core.invoke import run
    except ImportError as exc:
        print(f"tool: engine unavailable: {exc}", file=sys.stderr)
        return 1
'''

_PLANTED_RAW_RESOLVER = '''
import sys
from cc_invoke import require_dispatch_engine_on_path

def main():
    try:
        require_dispatch_engine_on_path()
    except RuntimeError as exc:
        sys.stderr.write("AGENT_KLABAUTER_ROOT resolution failed: " + str(exc))
        print(str(exc))
        return 3
'''

_PLANTED_NESTED_IMPORT = '''
def main(flag):
    try:
        if flag:
            from coordinator_core.x import y
    except (RuntimeError, ImportError) as exc:
        print(f"check failed: {exc}")
'''

_CORRECT_HANDLER = '''
import sys

def main():
    try:
        from coordinator_core.invoke import run
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message

        print(message("tool", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
'''

_CORRECT_VIA_LOCAL_HELPER = '''
import sys
from engine_failure import message

def _text(exc):
    return message("tool", exc, effect="ran")

def main():
    try:
        from coordinator_core.invoke import run
    except (RuntimeError, ImportError) as exc:
        print(_text(exc), file=sys.stderr)
        return 1
'''

_REFUSAL_IN_SEPARATE_BRANCH = '''
import sys
from engine_failure import message

def main():
    try:
        from coordinator_core.invoke import run
    except RuntimeError as exc:
        if getattr(exc, "op", None):
            print(f"refused: {exc}", file=sys.stderr)
        else:
            print(message("tool", exc, effect="did not run"), file=sys.stderr)
        return 1
'''

_REFUSAL_IN_SAME_BRANCH = '''
import sys
from engine_failure import message

def main():
    try:
        from coordinator_core.invoke import run
    except RuntimeError as exc:
        print(message("tool", exc, effect="did not run"), file=sys.stderr)
        print(f"detail: {exc}", file=sys.stderr)
        return 1
'''

_RERAISE_WITH_TEXT = '''
def load():
    try:
        from coordinator_core.x import y
    except ImportError as exc:
        raise RuntimeError(f"not importable: {exc}") from exc
'''

_PLANTED_RAW_VIA_WRAPPER = '''
import sys

def _load_main():
    from coordinator_core.invoke import run
    return run

def main():
    try:
        run = _load_main()
    except ImportError as exc:
        print(f"tool: engine unavailable: {exc}", file=sys.stderr)
        return 1
'''

_CORRECT_VIA_WRAPPER = '''
import sys
from engine_failure import message

def _load_main():
    from coordinator_core.invoke import run
    return run

def main():
    try:
        run = _load_main()
    except ImportError as exc:
        print(message("tool", exc, effect="did not run"), file=sys.stderr)
        return 1
'''

_WRAPPER_THAT_DOES_NOT_TOUCH_THE_ENGINE = '''
def _parse():
    return 1

def main():
    try:
        _parse()
    except RuntimeError as exc:
        print(f"bad: {exc}")
'''

_NOT_AN_ENGINE_TRY = '''
def parse(text):
    try:
        return int(text)
    except RuntimeError as exc:
        print(f"bad number: {exc}")
'''


@pytest.mark.parametrize(
    "source",
    [_PLANTED_RAW_IMPORT, _PLANTED_RAW_RESOLVER, _PLANTED_NESTED_IMPORT, _REFUSAL_IN_SAME_BRANCH, _PLANTED_RAW_VIA_WRAPPER],
    ids=["raw-import", "raw-resolver", "nested-import-names-importerror", "refusal-in-the-helper-branch", "raw-via-same-file-wrapper"],
)
def test_a_planted_raw_handler_fails_the_scan(source):
    assert scan_source(source), source


@pytest.mark.parametrize(
    "source",
    [
        _CORRECT_HANDLER,
        _CORRECT_VIA_LOCAL_HELPER,
        _REFUSAL_IN_SEPARATE_BRANCH,
        _RERAISE_WITH_TEXT,
        _NOT_AN_ENGINE_TRY,
        _CORRECT_VIA_WRAPPER,
        _WRAPPER_THAT_DOES_NOT_TOUCH_THE_ENGINE,
    ],
    ids=[
        "helper",
        "local-helper",
        "refusal-in-a-separate-branch",
        "reraise-wrapped",
        "not-an-engine-try",
        "wrapper-with-helper",
        "wrapper-off-the-engine",
    ],
)
def test_a_correct_or_unrelated_handler_passes_the_scan(source):
    assert scan_source(source) == [], source


def test_the_scan_reads_the_scope_it_names():
    rel = {p.relative_to(_REPO).as_posix() for p in _scan_files()}
    assert len(rel) > 300
    assert "coordinator/bin/coordinator-invoke.py" in rel
    assert "coordinator/lib/detect-hardware.py" in rel
    assert "coordinator/scripts/first-run.py" in rel
    assert "bin/agent-klabauter-doctor-probe.py" in rel
    assert "coordinator/bin/hook-run.py" not in rel
    assert not any("/tests/" in r or Path(r).name.startswith("test_") for r in rel)


def test_no_engine_failure_handler_prints_a_raw_exception():
    hits = scan_repo()
    assert hits == [], "engine-failure handlers that format the caught exception:\n" + "\n".join(hits)
