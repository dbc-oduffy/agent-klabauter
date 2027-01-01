"""The two door short-running basenames own no synchronous agent child.

The door arms its 600-second cold-child watchdog only for the argv forms
`door_cold_route_is_short` admits. These tests parse that table and predicate, trace the
admitted routes' import and spawn graph, and pin that none reaches an agent launcher.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOOR = _REPO_ROOT / "coordinator_core" / "warm" / "door"
_BIN = _REPO_ROOT / "coordinator" / "bin"

_AGENT_MODULE_PREFIXES = (
    "coordinator_core.agent_pipe",
    "coordinator_core.codex_runner",
    "coordinator_core.unimatrix",
    "_unimatrix",
    "unimatrix",
)
_AGENT_EXES = {"claude", "codex", "grok", "agy", "gemini", "unimatrix"}
_SPAWN_CALLS = {
    "run", "Popen", "call", "check_call", "check_output", "run_forwarding", "system", "execv",
    "execvp", "execvpe", "execve", "posix_spawn", "posix_spawnp", "spawnv", "spawnvp",
}


def _door(name: str) -> str:
    return (_DOOR / name).read_text(encoding="utf-8")


def _short_table() -> set[str]:
    match = re.search(
        r"door_short_running_basenames\[\]\s*=\s*\{(.*?)\};", _door("door_core.c"), re.DOTALL
    )
    assert match, "door_short_running_basenames table not found in door_core.c"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def _entry_script(basename: str) -> Path:
    path = _BIN / f"{basename}.py"
    assert path.is_file(), f"short-running basename {basename} has no entry script {path}"
    return path


def _module_path(name: str) -> Path | None:
    base = _REPO_ROOT / Path(*name.split("."))
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    return None


def _module_level_nodes(tree: ast.AST):
    """Nodes that run at import time: everything except function and lambda bodies."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                stack.append(child)


def _imported_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in _module_level_nodes(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names |= {f"{node.module}.{a.name}" for a in node.names}
    return names


def _import_closure(module: str) -> dict[str, Path]:
    """Repo-local modules (and their parent packages) transitively imported by `module`."""
    seen: dict[str, Path] = {}
    todo = [module]
    while todo:
        name = todo.pop()
        if name in seen or not name.startswith("coordinator_core"):
            continue
        path = _module_path(name)
        if path is None:
            continue
        seen[name] = path
        parts = name.split(".")
        todo.extend(".".join(parts[:i]) for i in range(1, len(parts)))
        todo.extend(_imported_names(ast.parse(path.read_text(encoding="utf-8"))))
    return seen


def _is_agent_module(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in _AGENT_MODULE_PREFIXES)


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _spawn_calls(tree: ast.AST) -> list[str]:
    return [_call_name(n) for n in ast.walk(tree)
            if isinstance(n, ast.Call) and _call_name(n) in _SPAWN_CALLS]


def _agent_literals(tree: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in _AGENT_EXES}


def _predicate() -> str:
    match = re.search(r"door_cold_route_is_short\(.*?\n\}\n", _door("door_core.h"), re.DOTALL)
    assert match, "door_cold_route_is_short not found in door_core.h"
    return match.group(0)


def test_the_short_table_names_exactly_two_basenames_with_entry_scripts():
    table = _short_table()
    assert table == {"coordinator-invoke", "coordinator-ceremony-hook"}
    for basename in table:
        _entry_script(basename)


def test_the_predicate_admits_only_invoke_ping_and_hook_check():
    predicate = _predicate()
    assert len(re.findall(r"strcmp\(arg,", predicate)) == 2
    assert 'argc == 2 && strcmp(arg, "ping") == 0' in predicate
    assert 'strcmp(arg, "--check") == 0' in predicate


def test_invoke_ping_route_reaches_no_agent_launcher():
    invoke_tree = ast.parse(_entry_script("coordinator-invoke").read_text(encoding="utf-8"))
    assert not _spawn_calls(invoke_tree), "the invoke entry script spawns a child itself"
    closure = _import_closure("coordinator_core.ops.ping")
    assert "coordinator_core.ops.ping" in closure
    agent = sorted(m for m in closure if _is_agent_module(m))
    assert not agent, f"the ping route imports agent launchers: {agent}"
    ping_tree = ast.parse(closure["coordinator_core.ops.ping"].read_text(encoding="utf-8"))
    assert not _spawn_calls(ping_tree), "the ping op spawns a child"
    agent_literals = {m: _agent_literals(ast.parse(p.read_text(encoding="utf-8")))
                      for m, p in closure.items()}
    assert not {m: v for m, v in agent_literals.items() if v}


def test_hook_check_route_spawns_nothing_and_returns_before_the_run_mode_spawn():
    source = _entry_script("coordinator-ceremony-hook").read_text(encoding="utf-8")
    tree = ast.parse(source)
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    check_if = [
        n for n in main.body
        if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == "check_mode"
    ][-1]
    assert not _spawn_calls(check_if), "the --check branch spawns a child"
    assert isinstance(check_if.body[-1], ast.Return), "the --check branch falls through to run mode"
    before = ast.Module(body=main.body[: main.body.index(check_if) + 1], type_ignores=[])
    assert not _spawn_calls(before), "a spawn precedes the end of the --check branch"
    assert not _agent_literals(before)
    run_spawn = [n for n in ast.walk(main)
                 if isinstance(n, ast.Call) and _call_name(n) == "run_forwarding"]
    assert run_spawn and min(n.lineno for n in run_spawn) > check_if.end_lineno


def test_hook_check_route_imports_no_agent_launcher_and_launchability_does_not_spawn():
    closure = _import_closure("coordinator_core.ceremony_config.launchability")
    assert "coordinator_core.ceremony_config.launchability" in closure
    assert not [m for m in closure if _is_agent_module(m)]
    for module, path in closure.items():
        assert not _spawn_calls(ast.parse(path.read_text(encoding="utf-8"))), module


def test_hook_run_mode_is_outside_the_short_predicate():
    predicate = _predicate()
    assert 'strcmp(basename, "coordinator-ceremony-hook") == 0 &&' in predicate
    hook_clause = predicate.split('"coordinator-ceremony-hook"', 1)[1]
    assert hook_clause.count("strcmp(arg,") == 1 and '"--check"' in hook_clause


def test_the_86400_fallback_is_a_separate_constant_from_the_600_second_watchdog():
    header = _door("door_core.h")
    watchdog = re.search(r"#define DOOR_COLD_CHILD_DEADLINE_S\s+(\d+)", header)
    assert watchdog and int(watchdog.group(1)) == 600
    wait_cap = "dw_number(value, 86400, &limit)"  # `--for` of the launcher's wait command, no child of its own
    for name in ("door_core.h", "door_core.c", "door_posix.c", "door.c"):
        source = "\n".join(line for line in _door(name).splitlines() if wait_cap not in line)
        assert not re.search(r"\b86400(?:000)?u?\b", source), (
            f"{name} carries the 86400 value the door watchdog must not share"
        )
    workflow = (_REPO_ROOT / "coordinator_core" / "codex_runner" / "workflow.py").read_text(
        encoding="utf-8"
    )
    cap = re.search(r"timeout_s > 86400:\n\s+raise AgentFailed\(([^)]*)\)", workflow)
    assert cap and "within (0, 86400]" in cap.group(1)
    assert "DOOR_COLD_CHILD_DEADLINE_S" not in workflow
