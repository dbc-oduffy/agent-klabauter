"""Enumerating pin: no agent-invocation site carries a fixed wall deadline.

Scans the named agent-turn functions (and every adapter `deliver`) by AST, and the door's child-wait
code textually. Probe and handshake bounds are exempt by name in EXEMPT.
"""
import ast
import re
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parents[1]
ADAPTERS = BIN / "_unimatrix" / "adapters"
CORE = REPO / "coordinator_core"
DOOR = CORE / "warm" / "door"

# file -> qualified function names whose bodies (nested functions included) are agent-turn waits
SITES = {
    ADAPTERS / "grok.py": ["deliver", "GrokAdapter.deliver"],
    ADAPTERS / "agy.py": ["await_reply", "agy_turn", "AgyAdapter.deliver"],
    BIN / "unimatrix-peer-agy.py": ["agy_turn"],
    BIN / "unimatrix-peer-codex.py": [
        "WsClient.call", "exec_turn", "queue_turn", "stdio_turn", "codex_turn"],
    CORE / "agent_pipe" / "acp.py": ["AcpDriver.__init__", "AcpDriver.prompt"],
    CORE / "agent_pipe" / "codex_app_server.py": ["deliver", "CodexAppServerDriver.__init__"],
    CORE / "codex_runner" / "grok.py": ["_read_stream", "review_run"],
    CORE / "codex_runner" / "agy.py": ["AgyConversation.__init__", "AgyConversation.send"],
}

# Named bounds that are not model-turn deadlines: handshake, probe or leg-socket delivery bounds.
EXEMPT = {
    "to_leg": "leg-socket handshake write, not a model turn",
    "start_thread": "codex thread-start handshake",
    "socket probes": "create_connection/settimeout/join bounds on a probe",
}

MODULE_CONSTANT_CEILING = 60


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _find(tree, qualname):
    scope = tree
    node = None
    for part in qualname.split("."):
        node = next((n for n in getattr(scope, "body", [])
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == part), None)
        if node is None:
            return None
        scope = node
    return node


def _is_num(node):
    return (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool))


def _name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _unbounded_param_names(func, enclosing):
    """Names that are a parameter, defaulting to None or no default-bound number, of func or an enclosing function."""
    names = set()
    for fn in [func, *enclosing]:
        a = fn.args
        pos = a.posonlyargs + a.args
        defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
        pairs = list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults))
        for arg, d in pairs:
            if d is not None and not (isinstance(d, ast.Constant) and d.value is None):
                names.discard(arg.arg)
            elif d is not None:
                names.add(arg.arg)
    return names


def _bound_ok(value, none_params):
    if isinstance(value, ast.Constant) and value.value is None:
        return True
    return isinstance(value, ast.Name) and value.id in none_params


def scan_function(func):
    """Return violation strings for a function node; nested functions are scanned with their enclosing params."""
    out = []

    def visit(fn, enclosing):
        none_params = _unbounded_param_names(fn, enclosing)
        a = fn.args
        pos = a.posonlyargs + a.args
        defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
        for arg, d in list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults)):
            if "timeout" in arg.arg.lower() and _is_num(d):
                out.append(f"{fn.name}: parameter {arg.arg} defaults to {d.value}")

        def walk(node):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(child, [fn, *enclosing])
                    continue
                if isinstance(child, ast.Call):
                    f = _name(child.func)
                    if f == "wait_for":
                        t = child.args[1] if len(child.args) > 1 else next(
                            (k.value for k in child.keywords if k.arg == "timeout"), None)
                        if t is not None and not _bound_ok(t, none_params):
                            out.append(f"{fn.name}: wait_for with a bounded timeout at line {child.lineno}")
                    elif f == "timeout" and isinstance(child.func, ast.Attribute) and child.args:
                        if not _bound_ok(child.args[0], none_params):
                            out.append(f"{fn.name}: asyncio.timeout bound at line {child.lineno}")
                    for k in ([] if f == "wait_for" else child.keywords):
                        if k.arg and "timeout" in k.arg.lower() and not _bound_ok(k.value, none_params):
                            out.append(f"{fn.name}: {f}({k.arg}=...) bounded at line {child.lineno}")
                walk(child)

        walk(fn)

    visit(func, [])
    return out


def scan_module_constants(tree):
    out = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and _is_num(n.value) and n.value.value > MODULE_CONSTANT_CEILING:
            for t in n.targets:
                if isinstance(t, ast.Name) and "TIMEOUT" in t.id.upper():
                    out.append(f"module constant {t.id} = {n.value.value}")
    return out


def _deliver_nodes(tree):
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "deliver":
            yield "deliver", n
        elif isinstance(n, ast.ClassDef):
            for m in n.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == "deliver":
                    yield f"{n.name}.deliver", m


def scan_source(path, names, text=None):
    tree = ast.parse(text if text is not None else path.read_text(encoding="utf-8"))
    out = scan_module_constants(tree)
    for q in names:
        node = _find(tree, q)
        if node is None:
            out.append(f"listed function {q} not found in {path.name}: update the test with the rename")
        else:
            out += scan_function(node)
    return out


@pytest.mark.parametrize("path", list(SITES), ids=lambda p: p.name)
def test_named_agent_sites_carry_no_fixed_deadline(path):
    assert scan_source(path, SITES[path]) == []


@pytest.mark.parametrize("path", sorted(ADAPTERS.glob("*.py")), ids=lambda p: p.name)
def test_every_adapter_deliver_carries_no_fixed_deadline(path):
    tree = _tree(path)
    bad = scan_module_constants(tree)
    for q, node in _deliver_nodes(tree):
        bad += [f"{q}: {v}" for v in scan_function(node)]
    assert bad == []


def test_exempt_names_still_exist_or_are_documented():
    assert set(EXEMPT) == {"to_leg", "start_thread", "socket probes"}
    assert _find(_tree(ADAPTERS / "agy.py"), "to_leg") is not None
    assert _find(_tree(BIN / "unimatrix-peer-codex.py"), "start_thread") is not None


# --- non-vacuity: the scanner turns red on each regression shape ---------------------------------

def _scan_mutated(path, old, new):
    src = path.read_text(encoding="utf-8")
    assert old in src, f"mutation anchor {old!r} missing from {path.name}"
    return scan_source(path, SITES[path], text=src.replace(old, new, 1))


def test_await_reply_regaining_timeout_600_is_red():
    bad = _scan_mutated(ADAPTERS / "agy.py",
                        "async def await_reply(path, baseline, is_alive, interval=1.0):",
                        "async def await_reply(path, baseline, is_alive, timeout=600, interval=1.0):")
    assert any("await_reply" in v and "timeout" in v for v in bad)


def test_codex_exec_turn_numeric_default_is_red():
    bad = _scan_mutated(BIN / "unimatrix-peer-codex.py",
                        "async def exec_turn(thread_id, text, timeout=None)",
                        "async def exec_turn(thread_id, text, timeout=600)")
    assert any("exec_turn" in v for v in bad)


def test_codex_timeout_constant_over_ceiling_is_red():
    src = (BIN / "unimatrix-peer-codex.py").read_text(encoding="utf-8")
    bad = scan_source(BIN / "unimatrix-peer-codex.py", SITES[BIN / "unimatrix-peer-codex.py"],
                      text="TURN_TIMEOUT = 600\n" + src)
    assert any("TURN_TIMEOUT" in v for v in bad)
    ok = scan_source(BIN / "unimatrix-peer-codex.py", SITES[BIN / "unimatrix-peer-codex.py"],
                     text="PROBE_TIMEOUT = 30\n" + src)
    assert ok == []


def test_wait_for_numeric_and_subprocess_timeout_are_red():
    src = (
        "import asyncio, subprocess\n"
        "async def f(ws):\n"
        "    await asyncio.wait_for(ws.recv(), timeout=600)\n"
        "    subprocess.run(['x'], timeout=30)\n"
    )
    bad = scan_function(ast.parse(src).body[1])
    assert len(bad) == 2
    ok = ast.parse("async def f(ws, timeout=None):\n    await asyncio.wait_for(ws.recv(), timeout=timeout)\n")
    assert scan_function(ok.body[0]) == []


def test_core_prompt_constants_regaining_a_deadline_are_red():
    acp_path = CORE / "agent_pipe" / "acp.py"
    bad = scan_source(acp_path, SITES[acp_path],
                      text="PROMPT_TIMEOUT_S = 600.0\n" + acp_path.read_text(encoding="utf-8"))
    assert any("PROMPT_TIMEOUT_S" in v for v in bad)
    grok_path = CORE / "codex_runner" / "grok.py"
    bad = scan_source(grok_path, SITES[grok_path],
                      text="GROK_TIMEOUT_S = 900\n" + grok_path.read_text(encoding="utf-8"))
    assert any("GROK_TIMEOUT_S" in v for v in bad)


def test_core_read_stream_with_a_timeout_param_is_red():
    p = CORE / "codex_runner" / "grok.py"
    src = p.read_text(encoding="utf-8")
    old = "def _read_stream(proc: subprocess.Popen, events_path: Path) -> _Stream:"
    assert old in src
    bad = scan_source(p, SITES[p], text=src.replace(old, old.replace("events_path: Path)", "events_path: Path, timeout_s=900)")))
    assert any("_read_stream" in v and "timeout_s" in v for v in bad)


def test_missing_listed_function_is_red():
    bad = scan_source(ADAPTERS / "agy.py", ["no_such_agent_turn"])
    assert any("not found" in v for v in bad)


def test_new_adapter_deliver_with_deadline_is_red():
    src = "class NewAdapter:\n    async def deliver(self, peer, text, timeout=600):\n        pass\n"
    nodes = list(_deliver_nodes(ast.parse(src)))
    assert nodes and scan_function(nodes[0][1])


# --- full enumeration of coordinator_core/agent_pipe and coordinator_core/codex_runner ------------

FULL_DIRS = [CORE / "agent_pipe", CORE / "codex_runner"]

FULL_EXEMPT_FILES = {
    "workflow.py": "run_agent caller-budgeted deadline (timeout_s=3600, capped at 86400): the separate long "
                   "fallback, distinct from the 600-second agent-turn incident",
}


def _full_files():
    return sorted(p for d in FULL_DIRS for p in d.glob("*.py") if p.name not in FULL_EXEMPT_FILES)


def _num_constants(tree):
    out = {}
    for n in tree.body:
        value = n.value if isinstance(n, (ast.Assign, ast.AnnAssign)) else None
        if _is_num(value):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    out[t.id] = value.value
    return out


def _resolve(node, consts):
    if _is_num(node):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def scan_full_module(tree):
    """Violations anywhere in a module: a wall bound above the ceiling as constant, default or timeout kwarg."""
    consts = _num_constants(tree)
    out = []
    for name, v in consts.items():
        upper = name.upper()
        if ("TIMEOUT" in upper or upper.endswith("_IDLE_S")) and v > MODULE_CONSTANT_CEILING:
            out.append(f"module constant {name} = {v}")
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = fn.args
            pos = a.posonlyargs + a.args
            defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
            for arg, d in list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults)):
                v = _resolve(d, consts) if d is not None else None
                if v is not None and "timeout" in arg.arg.lower() and v > MODULE_CONSTANT_CEILING:
                    out.append(f"{fn.name}: parameter {arg.arg} defaults to {v}")
        elif isinstance(fn, ast.Call):
            f = _name(fn.func)
            cands = [(k.arg, k.value) for k in fn.keywords if k.arg and "timeout" in k.arg.lower()]
            if f == "wait_for" and len(fn.args) > 1:
                cands.append(("timeout", fn.args[1]))
            for k, val in cands:
                v = _resolve(val, consts)
                if v is not None and v > MODULE_CONSTANT_CEILING:
                    out.append(f"{f}({k}=...) bounded to {v} at line {fn.lineno}")
    return out


@pytest.mark.parametrize("path", _full_files(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_agent_pipe_and_codex_runner_carry_no_fixed_agent_wall_bound(path):
    assert scan_full_module(_tree(path)) == []


def test_full_enumeration_covers_both_directories_and_the_named_bounds():
    files = {f"{p.parent.name}/{p.name}" for p in _full_files()}
    assert {"agent_pipe/codex_app_server.py", "agent_pipe/reviewer_run.py", "agent_pipe/acp.py",
            "codex_runner/review.py", "codex_runner/execute.py", "codex_runner/grok.py"} <= files
    assert set(FULL_EXEMPT_FILES) == {"workflow.py"}
    assert (CORE / "codex_runner" / "workflow.py").exists()


def test_full_scanner_turns_red_on_each_named_bound_shape():
    assert scan_full_module(ast.parse("_DEFAULT_TIMEOUT_S = 600.0\n"))
    assert scan_full_module(ast.parse("EXECUTE_TIMEOUT_S = 3600\n"))
    assert scan_full_module(ast.parse("GROK_IDLE_S = 180\n"))
    assert scan_full_module(ast.parse(
        "DEFAULT_TIMEOUT_S = 1800.0\ndef run(timeout: float = DEFAULT_TIMEOUT_S):\n    pass\n"))
    assert scan_full_module(ast.parse(
        "CODEX_TIMEOUT_S = 900\ndef f(proc):\n    proc.wait(timeout=CODEX_TIMEOUT_S)\n"))
    assert scan_full_module(ast.parse("def f(proc):\n    proc.communicate(timeout=3600)\n"))


def test_full_scanner_leaves_probe_and_reap_bounds_alone():
    ok = ("HANDSHAKE_TIMEOUT_S = 15.0\n"
          "def f(proc, timeout=None):\n    proc.wait(timeout=5)\n    proc.communicate(timeout=timeout)\n"
          "def g(timeout: float = HANDSHAKE_TIMEOUT_S):\n    pass\n")
    assert scan_full_module(ast.parse(ok)) == []


# --- door: no long watchdog, child watchdog only on the short-running branch ----------------------

def _door(name):
    return (DOOR / name).read_text(encoding="utf-8")


def door_posix_violations(src):
    out = []
    if re.search(r"CHILD_LONG", src):
        out.append("door_posix.c names a CHILD_LONG deadline")
    for m in re.finditer(r"door_wd_arm\(door_wd_seconds\(\"COORDINATOR_DOOR_TEST_CHILD_S\"", src):
        if "door_basename_is_short_running(" not in src[max(0, m.start() - 160):m.start()]:
            out.append("child watchdog armed outside the short-running branch")
    if not re.search(r"door_wd_arm\(door_wd_seconds\(\"COORDINATOR_DOOR_TEST_CHILD_S\"", src):
        out.append("short-running child watchdog arm not found: update the test")
    return out


def door_win_violations(src):
    out = []
    if re.search(r"CHILD_LONG", src):
        out.append("door.c names a CHILD_LONG deadline")
    if not re.search(r"WaitForSingleObject\(pi\.hProcess,\s*child_wait_ms\)\s*==\s*WAIT_TIMEOUT", src):
        out.append("cold-child wait not found: update the test")
    if not re.search(r"DWORD\s+child_wait_ms\s*=\s*INFINITE\s*;", src):
        out.append("cold-child wait is bounded for a non-short child")
    for m in re.finditer(r"child_wait_ms\s*=\s*([^;]*);", src):
        if m.group(1).strip() != "INFINITE" and not re.search(
                r"if \(child_is_short\) \{[^}]*" + re.escape(m.group(0)), src):
            out.append("cold-child wait is bounded outside the short-running branch")
    return out


def test_door_core_header_defines_no_long_deadline():
    assert "CHILD_LONG" not in _door("door_core.h")


def test_door_posix_arms_child_watchdog_only_for_short_running():
    assert door_posix_violations(_door("door_posix.c")) == []


def test_door_windows_waits_infinitely_for_non_short_child():
    assert door_win_violations(_door("door.c")) == []


def test_door_scanners_turn_red_on_regression():
    posix = _door("door_posix.c")
    armed = re.sub(r"if \(door_basename_is_short_running\(door_entrypoint_basename\(\)\)\) \{\n(\s*door_wd_arm\(door_wd_seconds\(\"COORDINATOR_DOOR_TEST_CHILD_S\".*\n)\s*\}",
                   r"\1", posix, count=1)
    assert armed != posix and door_posix_violations(armed)
    assert door_posix_violations(posix + "\ndoor_wd_arm(DOOR_COLD_CHILD_LONG_DEADLINE_S);\n")
    win = _door("door.c")
    bounded = win.replace("DWORD child_wait_ms = INFINITE;", "DWORD child_wait_ms = 86400000u;", 1)
    assert bounded != win and door_win_violations(bounded)
