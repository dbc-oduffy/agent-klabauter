"""Enumerating pin: no agent-invocation site carries a fixed wall deadline.

Scans peer turns, adapter deliveries, agent_pipe and codex_runner by AST, and checks emitted
Verify waits and the door's child waits.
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
        "WsClient.call", "exec_turn", "queue_turn", "stdio_turn", "codex_turn", "_prime_face"],
    CORE / "agent_pipe" / "acp.py": ["AcpDriver.__init__", "AcpDriver.prompt"],
    CORE / "agent_pipe" / "codex_app_server.py": ["deliver", "CodexAppServerDriver.__init__"],
    CORE / "codex_runner" / "grok.py": ["_read_stream", "review_run"],
    CORE / "codex_runner" / "agy.py": ["AgyConversation.__init__", "AgyConversation.send"],
}

# Named bounds that are not model-turn deadlines: handshake, probe or leg-socket delivery bounds.
EXEMPT = {
    "to_leg": "leg-socket handshake write, not a model turn",
    "start_thread": "codex initialize and thread/start handshakes",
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

FULL_PACKAGES = ("agent_pipe", "codex_runner")

# An entry identifies one existing handshake, probe, poll or cleanup bound.
FULL_EXEMPT_BOUNDS = {
    "agent_pipe/acp.py": {
        ("AcpDriver.__init__", "handshake_timeout_s", "HANDSHAKE_TIMEOUT_S"),
        ("AcpDriver.__init__", "request_timeout_s", "REQUEST_TIMEOUT_S"),
        ("AcpDriver._request", "q.get", "timeout_s"),
        ("AcpDriver.shutdown", "proc.wait", "5"),
    },
    "agent_pipe/bridge.py": {
        ("Delivery.wait", "self.handle.wait", "timeout"),
        ("serve", "stop.wait", "poll_s"),
    },
    "agent_pipe/codex_app_server.py": {
        ("_Conn.next_message", "self.inbox.get", "wait"),
        ("_connect", "timeout", "_HANDSHAKE_TIMEOUT_S"),
        ("_connect", "conn.upgraded.wait", "0.05"),
        ("_connect", "proc.wait", "min(5, timeout)"),
        ("_initialize", "conn.upgraded.wait", "min(0.05, max(0, deadline - time.monotonic()))"),
        ("connect_loopback", "socket.create_connection", "timeout"),
        ("enqueue", "_connect", "_HANDSHAKE_TIMEOUT_S"),
        ("submission_state", "_connect", "0.2"),
        ("thread_busy", "_connect", "_HANDSHAKE_TIMEOUT_S"),
    },
    "agent_pipe/live.py": {("find_live", "run", "_TIMEOUT_S")},
    "agent_pipe/mailbox_advisory.py": {("_claim.lock", "held_lock", "0.02"), ("_publish_cutoff", "held_lock", "0.1")},
    "codex_runner/agy.py": {
        ("read_api_key", "run", "10"),
        ("AgyConversation.close", "self.proc.wait", "CLOSE_GRACE_S"),
        ("AgyConversation.close", "self._reader.join", "CLOSE_GRACE_S"),
    },
    "codex_runner/usage_index.py": {
        ("UsageIndex._connect", "sqlite3.connect", "1.0"),
        ("open_usage_index", "sqlite3.connect", "0"),
    },
    "codex_runner/resolve.py": {("login_status_mode", "run", "LOGIN_STATUS_TIMEOUT_S")},
    "codex_runner/sandbox_preflight.py": {("check_workspace_write", "proc.wait", "PROBE_CAP_S")},
    "codex_runner/workflow.py": {
        ("_enter_agy_startup_gate", "held_lock", "_AGY_STARTUP_LOCK_WAIT_S"),
        ("_agy_startup_settle", "proc.wait", "_AGY_STARTUP_SETTLE_S"),
        ("_NativeThreadObserver._watch", "self.stop.wait", "0.02"),
        ("_NativeThreadObserver.finish", "self.thread.join", "2"),
        ("_run_admitted", "slot_wait.request_and_wait", "min(remaining(), slot_wait.SLOT_WAIT_TIMEOUT_S)"),
        ("_run_admitted._watch", "watchdog_done.wait", "_STALL_POLL_S"),
        ("_run_admitted", "observer.thread.join", "2"),
        ("_provider_stream", "collector.wait", "5"),
        ("_append_canonical_usage", "held_lock", "0.05"),
        ("_record_execution", "held_lock", "0.05"),
        ("_budget_gateway_argv", "http.client.HTTPConnection", "0.5"),
        # Existing workflow child and retry budgets are outside C7's production writes.
        ("run_agent", "timeout_s", "3600"),
        ("run_agent", "_run_admitted", "max(timeout_s - (time.monotonic() - started), 0.001)"),
        ("run_agent", "_run_admitted", "stall_window_s"),
        ("run_agent", "run_agent", "remaining"),
        ("run_agent", "run_agent", "rem"),
        ("run_agent", "run_agent", "empty_remaining"),
        ("_run_admitted", "proc.communicate", "remaining()"),
    },
}


def _full_files(core=CORE):
    return sorted(
        path for package in FULL_PACKAGES for path in (core / package).rglob("*.py")
        if "tests" not in path.relative_to(core / package).parts
    )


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


def _scoped_nodes(node, scopes=()):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        scopes = (*scopes, node)
    yield node, scopes
    for child in ast.iter_child_nodes(node):
        yield from _scoped_nodes(child, scopes)


def scan_full_module(tree, module=""):
    """Find bounded defaults and waits throughout a production module."""
    out = []
    exempt = FULL_EXEMPT_BOUNDS.get(module, ())
    for name, v in _num_constants(tree).items():
        upper = name.upper()
        if (module, name, v) == ("codex_runner/workflow.py", "STALL_WINDOW_S", 900.0):
            continue  # Existing workflow watchdog, outside this row's production writes.
        if ("TIMEOUT" in upper or upper.endswith(("_IDLE_S", "STALL_WINDOW_S"))) and v > MODULE_CONSTANT_CEILING:
            out.append(f"module constant {name} = {v}")
    for node, scopes in _scoped_nodes(tree):
        scope = ".".join(n.name for n in scopes)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            pos = a.posonlyargs + a.args
            defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
            for arg, d in list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults)):
                if d is None or _bound_ok(d, set()) or not _bound_name(arg.arg):
                    continue
                value = ast.unparse(d)
                if (scope, arg.arg, value) not in exempt:
                    out.append(f"{scope}: parameter {arg.arg} defaults to {value}")
        elif isinstance(node, ast.Call):
            pos = {"wait_for": 1, "communicate": 1, "timeout": 0, "timeout_at": 0, "wait": 0}.get(_name(node.func))
            cands = [(k.arg, k.value) for k in node.keywords if k.arg and _bound_name(k.arg)]
            if pos is None and not cands:
                continue
            callee = ast.unparse(node.func)
            if callee in {"asyncio.wait", "concurrent.futures.wait"}:
                pos = 1
            if pos is not None and len(node.args) > pos:
                cands.append(("timeout", node.args[pos]))
            funcs = [n for n in reversed(scopes) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            none_params = _unbounded_param_names(funcs[0], funcs[1:]) if funcs and cands else set()
            for k, val in cands:
                if not _bound_ok(val, none_params) and (scope, callee, ast.unparse(val)) not in exempt:
                    out.append(f"{scope}: {callee}({k}=...) bounded at line {node.lineno}")
    return out


def _bound_name(name):
    return name != "timeout_cause" and ("timeout" in name or name in {"idle_s", "deadline_s", "stall_window_s"})


@pytest.mark.parametrize("path", _full_files(), ids=lambda p: p.relative_to(CORE).as_posix())
def test_agent_pipe_and_codex_runner_carry_no_fixed_agent_wall_bound(path):
    assert scan_full_module(_tree(path), path.relative_to(CORE).as_posix()) == []


def test_full_enumeration_covers_both_directories_and_the_named_bounds():
    files = {f"{p.parent.name}/{p.name}" for p in _full_files()}
    assert {"agent_pipe/codex_app_server.py", "agent_pipe/reviewer_run.py", "agent_pipe/acp.py",
            "codex_runner/review.py", "codex_runner/execute.py", "codex_runner/grok.py",
            "codex_runner/workflow.py"} <= files


@pytest.mark.parametrize("package", ["agent_pipe", "codex_runner"])
def test_discovers_new_nested_production_module_with_a_short_deadline(tmp_path, package):
    path = tmp_path / package / "nested" / "new_turn.py"
    path.parent.mkdir(parents=True)
    path.write_text("async def turn(ws):\n    await asyncio.wait_for(ws.recv(), 30)\n", encoding="utf-8")
    assert _full_files(tmp_path) == [path]
    assert scan_full_module(_tree(path))


def test_new_fixed_wait_in_workflow_remains_visible():
    path = CORE / "codex_runner" / "workflow.py"
    src = path.read_text(encoding="utf-8")
    extra = "\ndef new_turn(proc):\n    proc.wait(timeout=20)\n"
    assert scan_full_module(ast.parse(src), "codex_runner/workflow.py") == []
    assert scan_full_module(ast.parse(src + extra), "codex_runner/workflow.py")


def test_full_scanner_turns_red_on_each_named_bound_shape():
    assert scan_full_module(ast.parse("_DEFAULT_TIMEOUT_S = 600.0\n"))
    assert scan_full_module(ast.parse("EXECUTE_TIMEOUT_S = 3600\n"))
    assert scan_full_module(ast.parse("GROK_IDLE_S = 180\n"))
    assert scan_full_module(ast.parse(
        "DEFAULT_TIMEOUT_S = 1800.0\ndef run(timeout: float = DEFAULT_TIMEOUT_S):\n    pass\n"))
    assert scan_full_module(ast.parse(
        "CODEX_TIMEOUT_S = 900\ndef f(proc):\n    proc.wait(timeout=CODEX_TIMEOUT_S)\n"))
    assert scan_full_module(ast.parse("def f(proc):\n    proc.communicate(timeout=3600)\n"))


def test_execute_agent_wait_regaining_fixed_bound_is_red():
    path = CORE / "codex_runner" / "execute.py"
    source = path.read_text(encoding="utf-8")
    original = "stdout_text, _ = proc.communicate()"
    assert original in source
    changed = source.replace(original, "stdout_text, _ = proc.communicate(timeout=3600)", 1)
    assert scan_full_module(ast.parse(changed), "codex_runner/execute.py")


def test_full_scanner_leaves_probe_and_reap_bounds_alone():
    acp = CORE / "agent_pipe" / "acp.py"
    assert scan_full_module(_tree(acp), "agent_pipe/acp.py") == []
    assert scan_full_module(ast.parse("def f(proc, timeout=None):\n    proc.communicate(timeout=timeout)\n")) == []


def _verify_waits():
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    return {
        "scoped tests": emit._verify_test_launch_js("agent('scoped tests')"),
        "criterion judge": emit._verify_judge_block_js("agent('criterion judge')"),
        "emit wave tests": emit._owed_gates_green_js(None, repo_root=None, owed_scope={"C1": ["test_a.py"]}),
        "ask wave tests": ask_compose._wave_tests_green_js(None, repo_root=None, run_id="r1"),
    }


def _verify_violations(script):
    return re.findall(r"\b(?:Promise\s*\.\s*race|setTimeout)\s*\(|return your test_result within", script)


@pytest.mark.parametrize("leg", ["scoped tests", "criterion judge", "emit wave tests", "ask wave tests"])
def test_emitted_verify_agents_carry_no_fixed_wall_bound(leg):
    assert _verify_violations(_verify_waits()[leg]) == []


def test_emitted_verify_agent_regaining_fixed_result_race_is_red():
    script = _verify_waits()["criterion judge"]
    original = "await _judgeCall;"
    assert original in script
    raced = "await Promise.race([_judgeCall, new Promise((r) => setTimeout(r, 300000))]);"
    assert _verify_violations(script.replace(original, raced))


# --- door: no long watchdog, child watchdog only on the short-running branch ----------------------

def _door(name):
    return (DOOR / name).read_text(encoding="utf-8")


_POSIX_CHILD_ARM = r'door_wd_arm\(door_wd_seconds\("COORDINATOR_DOOR_TEST_CHILD_S"'
_POSIX_SHORT_ARM = (
    r"if \(door_cold_route_is_short\(door_entrypoint_basename\(\), argc, argc > 1 \? argv\[1\] : NULL\)\)"
    r"\s*\{\s*(" + _POSIX_CHILD_ARM + r"[^\n]+)\s*\}"
)


def door_posix_violations(src):
    out = []
    if re.search(r"CHILD_LONG", src):
        out.append("door_posix.c names a CHILD_LONG deadline")
    arms = {m.start() for m in re.finditer(_POSIX_CHILD_ARM, src)}
    short_arms = {m.start(1) for m in re.finditer(_POSIX_SHORT_ARM, src)}
    if arms - short_arms:
        out.append("child watchdog armed outside the short-running route")
    if not short_arms:
        out.append("short-running route child watchdog arm not found")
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


def _short_table():
    body = re.search(r"door_short_running_basenames\[\]\s*=\s*\{(.*?)\};", _door("door_core.c"), re.DOTALL).group(1)
    return set(re.findall(r'"([^"]+)"', body))


def _short_predicate():
    return re.search(r"door_cold_route_is_short\(.*?\n\}\n", _door("door_core.h"), re.DOTALL).group(0)


def test_only_two_exact_argv_forms_are_short_and_neither_is_a_launcher():
    assert _short_table() == {"coordinator-invoke", "coordinator-ceremony-hook"}
    predicate = _short_predicate()
    assert 'argc == 2 && strcmp(arg, "ping") == 0' in predicate
    assert 'strcmp(arg, "--check") == 0' in predicate
    assert len(re.findall(r"strcmp\(arg,", predicate)) == 2
    agent_names = re.compile(r"grok|codex|claude|agy|muse|mistral|unimatrix|launch|agent|peer", re.I)
    assert not [n for n in _short_table() if agent_names.search(n)]


def test_short_routes_cannot_own_an_agent_child():
    root = DOOR.parents[2]
    ping = (root / "coordinator_core" / "ops" / "ping.py").read_text(encoding="utf-8")
    assert not re.search(r"subprocess|Popen|os\.system|run_forwarding", ping)
    hook = (root / "coordinator" / "bin" / "coordinator-ceremony-hook.py").read_text(encoding="utf-8")
    check = hook.index("    if check_mode:\n        try:\n            from coordinator_core.ceremony_config import launchability")
    spawn = hook.index("run_forwarding(", check)
    assert "return 1" in hook[check:spawn] and "return 0" in hook[check:spawn]
    assert not re.search(r"run_forwarding|subprocess|Popen", hook[:check].split("def main", 1)[1])


def test_door_scanners_turn_red_on_regression():
    posix = _door("door_posix.c")
    armed = re.sub(_POSIX_SHORT_ARM, r"\1", posix, count=1)
    assert armed != posix and door_posix_violations(armed)
    assert door_posix_violations(posix + "\ndoor_wd_arm(DOOR_COLD_CHILD_LONG_DEADLINE_S);\n")
    win = _door("door.c")
    bounded = win.replace("DWORD child_wait_ms = INFINITE;", "DWORD child_wait_ms = 86400000u;", 1)
    assert bounded != win and door_win_violations(bounded)
