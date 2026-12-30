"""Regression: an engine process and its children import their own engine, never the cwd checkout.

The engine root under test defaults to this checkout; ENGINE_ROOT_UNDER_TEST points the
same tests at an installed copy. The cwd of every probe is a tmp checkout whose
coordinator_core is a decoy that writes a marker file when imported.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install.authoring_checkout_freshness import KLABAUTER_REGISTRY_KEY
from coordinator_core.warm import skew

ENGINE_ROOT = Path(os.environ.get("ENGINE_ROOT_UNDER_TEST") or Path(__file__).resolve().parents[2]).resolve()

_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STRIPPED_ENV = ("COORDINATOR_ENGINE_ROOT", "PYTHONPATH", "PYTHONSAFEPATH", "PYTHONHOME")

# Source scan scope: production Python only.
_SCAN_DIRS = ("coordinator_core", "coordinator/bin", "coordinator/lib")
_SKIP_PARTS = {"tests", "test", "test-fixtures", "benchmarks", "benchmark", "__pycache__"}

# Files whose coordinator_core spawns are safe without -P, each for a named reason.
_SCAN_EXCEPTIONS = {
    "coordinator/bin/lib/cc_invoke.py": "children start with cwd at the resolved engine root",
    "coordinator/bin/survey-consume-gate.py": "child starts with cwd at the engine root",
    "coordinator/bin/percolate-round.py": "the probe's flags list always carries -I",
    "coordinator_core/ops/workflow_fire/private_engine.py": "child starts with cwd at the engine root",
    "coordinator_core/group_em/roll_call_deliver.py": "worker starts with cwd at the engine root",
    "coordinator_core/host_hooks/codex_lifecycle.py": "child starts with cwd at the engine root",
    "coordinator_core/install/pruner_scheduler.py": "WorkingDirectory is the engine root (register_pruner_task(engine))",
    "coordinator_core/ops/agent_leg_remote.py": "child starts with cwd at its own job directory",
    "coordinator_core/ops/reverify_base_measure.py": "-c code inserts the engine root first on sys.path",
    "coordinator_core/workweek_complete/release/gates.py": "the probe asks which engine an export imports, so cwd is the subject",
}


def _make_decoy(base: Path) -> tuple[Path, Path]:
    checkout = base / "decoy-checkout"
    package = checkout / "coordinator_core"
    package.mkdir(parents=True)
    marker = base / "DECOY-IMPORTED"
    (package / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported')\n",
        encoding="utf-8",
    )
    (checkout / "pyproject.toml").write_text("[project]\nname = 'decoy'\n", encoding="utf-8")
    return checkout, marker


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
    env.update(extra)
    return env


def _run(argv: list[str], cwd: Path, env: dict[str, str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=180,
        creationflags=_NO_CONSOLE,
    )


@pytest.fixture()
def decoy(tmp_path: Path) -> tuple[Path, Path]:
    return _make_decoy(tmp_path)


@pytest.fixture(scope="module")
def engine_registry(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A registry naming a stamped copy of the engine under test: the entry points refuse an unstamped tree."""
    base = tmp_path_factory.mktemp("published")
    engine = base / "engine"
    shutil.copytree(
        ENGINE_ROOT / "coordinator_core", engine / "coordinator_core",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "native"), copy_function=_link_or_copy,
    )
    skew.write_engine_stamp(engine, "sha:cwd-checkout-test")
    registry = base / "registry"
    registry.mkdir()
    key = KLABAUTER_REGISTRY_KEY.partition(".")[2]
    (registry / "registry.local.toml").write_text(f'[repos]\n{key} = "{engine.as_posix()}"\n', encoding="utf-8")
    return registry


# ---- 1. cold entry points ------------------------------------------------

_ENTRY_POINTS = [
    ("coordinator-invoke.py", ["--help"], None, {0}),
    ("emit-dispatch-workflow.py", ["--help"], None, {0}),
    ("hook-run.py", ["--check-all"], "hooks.no_such\n", {2}),
]


@pytest.mark.parametrize("script,args,stdin,codes", _ENTRY_POINTS, ids=[e[0] for e in _ENTRY_POINTS])
def test_cold_entry_point_never_imports_the_cwd_checkout(decoy, engine_registry, script, args, stdin, codes):
    checkout, marker = decoy
    path = ENGINE_ROOT / "coordinator" / "bin" / script
    assert path.is_file(), path
    env = _clean_env(MACHINE_LOCAL_REGISTRY_DIR=str(engine_registry))
    result = _run([sys.executable, str(path), *args], checkout, env, stdin)
    assert result.returncode in codes, (result.returncode, result.stdout, result.stderr)
    assert result.stdout.strip() or result.stderr.strip(), "the entry point ran but said nothing"
    assert not marker.exists(), f"{script} imported the decoy coordinator_core from the cwd"
    assert str(checkout) not in result.stdout + result.stderr


# ---- 2. engine child ------------------------------------------------------

def _loaded_file(flags: list[str], checkout: Path) -> str:
    code = "import coordinator_core, sys; print(coordinator_core.__file__)"
    result = _run([sys.executable, *flags, "-c", code], checkout, _clean_env(PYTHONPATH=str(ENGINE_ROOT)))
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_dash_P_child_imports_the_engine_root_not_the_cwd(decoy):
    checkout, marker = decoy
    result = _run(
        [sys.executable, "-P", "-m", "coordinator_core.invoke", "--help"],
        checkout,
        _clean_env(PYTHONPATH=str(ENGINE_ROOT)),
    )
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "a -P -m child imported the cwd's coordinator_core"
    loaded = _loaded_file(["-P"], checkout)
    assert Path(loaded).resolve() == (ENGINE_ROOT / "coordinator_core" / "__init__.py").resolve()


def test_child_without_dash_P_imports_the_decoy(decoy):
    # Control: proves the decoy is able to outrank PYTHONPATH, so the -P assertions are not vacuous.
    checkout, marker = decoy
    _run(
        [sys.executable, "-m", "coordinator_core", "--help"],
        checkout,
        _clean_env(PYTHONPATH=str(ENGINE_ROOT)),
    )
    assert marker.exists()


# ---- 3. override and self-location keep their meaning ---------------------

_RESOLVE_SNIPPET = """
import json, os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "coordinator", "bin"))
import lib  # noqa: F401
import cc_invoke
script = sys.argv[3]
out = {}
os.environ["COORDINATOR_ENGINE_ROOT"] = sys.argv[2]
out["override"] = cc_invoke.resolve_engine_root(script)
os.environ["COORDINATOR_ENGINE_ROOT"] = os.path.join(sys.argv[2], "no-such-dir")
out["stale_override"] = cc_invoke.resolve_engine_root(script)
print(json.dumps(out))
"""


def test_engine_root_override_and_self_location_keep_their_meaning(decoy, tmp_path):
    checkout, marker = decoy
    own = tmp_path / "own-checkout"
    (own / "coordinator_core").mkdir(parents=True)
    (own / "pyproject.toml").write_text("[project]\nname = 'own'\n", encoding="utf-8")
    (own / "coordinator" / "bin").mkdir(parents=True)
    script = own / "coordinator" / "bin" / "emit-dispatch-workflow.py"
    script.write_text("", encoding="utf-8")
    named = tmp_path / "named-tree"
    named.mkdir()

    result = _run(
        [sys.executable, "-P", "-c", _RESOLVE_SNIPPET, str(ENGINE_ROOT), str(named), str(script)],
        checkout,
        _clean_env(PYTHONPATH=str(ENGINE_ROOT)),
    )
    assert result.returncode == 0, result.stderr
    answers = json.loads(result.stdout.strip().splitlines()[-1])
    assert Path(answers["override"]).resolve() == named.resolve()
    assert Path(answers["stale_override"]).resolve() == own.resolve()
    assert not marker.exists()


# ---- 4. source scan -------------------------------------------------------

def _module_constants(tree: ast.Module) -> dict[str, str]:
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = node.value.value
    return found


def _element_text(node: ast.AST, constants: dict[str, str]) -> str:
    text = ast.unparse(node)
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in constants:
            text += "\n" + constants[sub.id]
    return text


def scan_source(source: str, module: str) -> list[tuple[int, str]]:
    """Return (lineno, form) for each argv that runs a coordinator_core module with `-m`
    or imports it from `-c` code without `-P` (or `-I`) ahead of it."""
    tree = ast.parse(source)
    constants = _module_constants(tree)
    findings: list[tuple[int, str]] = []
    compared = {id(side) for node in ast.walk(tree) if isinstance(node, ast.Compare) for side in (node.left, *node.comparators)}
    for node in ast.walk(tree):
        if id(node) in compared:
            continue
        if isinstance(node, (ast.List, ast.Tuple)):
            elements = list(node.elts)
        elif isinstance(node, ast.Call):
            elements = list(node.args)
        else:
            continue
        for index, element in enumerate(elements[:-1]):
            if not (isinstance(element, ast.Constant) and element.value in ("-m", "-c")):
                continue
            target = elements[index + 1]
            text = _element_text(target, constants)
            if element.value == "-m":
                is_engine = "coordinator_core" in text or (
                    isinstance(target, ast.Name) and target.id == "__name__" and module.startswith("coordinator_core")
                )
            else:
                is_engine = "coordinator_core" in text and ("import" in text)
            if not is_engine:
                continue
            guarded = any(
                isinstance(prior, ast.Constant) and prior.value in ("-P", "-I") for prior in elements[:index]
            )
            if not guarded:
                findings.append((element.lineno, element.value))
    return findings


def test_scan_flags_an_unguarded_spawn_and_accepts_a_guarded_one():
    bad = 'import sys\nargv = [sys.executable, "-m", "coordinator_core.invoke", "x"]\n'
    good = 'import sys\nargv = [sys.executable, "-P", "-m", "coordinator_core.invoke", "x"]\n'
    bad_c = 'import sys\nCODE = "import coordinator_core"\nargv = [sys.executable, "-c", CODE]\n'
    good_c = 'import sys\nCODE = "import coordinator_core"\nargv = [sys.executable, "-P", "-c", CODE]\n'
    self_m = 'import sys\nargv = [sys.executable, "-m", __name__]\n'
    unrelated = 'argv = ["git", "-c", "core.x=1", "commit", "-m", "msg"]\n'
    compared = 'ok = args[:2] != ["-m", "coordinator_core.invoke"]\n'
    assert not scan_source(compared, "coordinator_core.x")
    assert scan_source(bad, "coordinator_core.x")
    assert not scan_source(good, "coordinator_core.x")
    assert scan_source(bad_c, "coordinator_core.x")
    assert not scan_source(good_c, "coordinator_core.x")
    assert scan_source(self_m, "coordinator_core.x")
    assert not scan_source(self_m, "elsewhere.x")
    assert not scan_source(unrelated, "coordinator_core.x")


def _production_files() -> list[Path]:
    files: list[Path] = []
    for rel in _SCAN_DIRS:
        base = ENGINE_ROOT / rel
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            parts = set(path.relative_to(ENGINE_ROOT).parts)
            name = path.name
            if parts & _SKIP_PARTS or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
                continue
            files.append(path)
    return files


def test_no_production_spawn_lets_the_cwd_outrank_the_engine_root():
    unsafe: list[str] = []
    scanned = 0
    for path in _production_files():
        rel = path.relative_to(ENGINE_ROOT).as_posix()
        if rel in _SCAN_EXCEPTIONS:
            continue
        try:
            source = path.read_text(encoding="utf-8")
            module = rel[:-3].replace("/", ".")
            findings = scan_source(source, module)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        scanned += 1
        unsafe.extend(f"{rel}:{lineno} python {form} runs coordinator_core without -P" for lineno, form in findings)
    assert scanned > 100, f"the scan read {scanned} files; the scope is wrong"
    assert not unsafe, "\n".join(unsafe)
