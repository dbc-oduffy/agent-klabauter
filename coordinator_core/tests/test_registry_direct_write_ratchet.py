"""Ratchet: no tracked non-test function writes a registry file except through machine-local's durable writer."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from typing import Iterable

import pytest

REPO = Path(__file__).resolve().parents[2]
WRITER_FILE = "coordinator/templates/bin/_machine_local.py"
_REGISTRY_NAME = re.compile(r"(^|[\\/])registry(\.local)?\.toml$")
_SEED_CONST_NAMES = {"REGISTRY_FILE", "_ML_REGISTRY_TOML_NAME"}
_SHUTIL_WRITES = {"copy", "copy2", "copyfile", "copyfileobj", "copytree", "move"}
_OS_WRITES = {"replace", "rename"}
_PATH_WRITES = {"write_text", "write_bytes"}

# "path::function": reason the function never writes a live machine-local registry.
ALLOWLIST: dict[str, str] = {
    "coordinator/bin/check-dispatch-event-parity.py::_arm": (
        "seeds registry.toml in the private tmp settings home the compared hook scripts run under"
    ),
    "coordinator/bin/warm-idle-cpu-measure.py::write_settings_home": (
        "seeds registry.toml in the measurement's private settings home under its work dir"
    ),
    "coordinator/bin/lib/unimatrix_test_home.py::settings_home_copy": (
        "copies the live registry INTO an isolated tmp home; never writes the live one"
    ),
    "coordinator_core/testing/registry_sandbox.py::sandbox_registry_dir": (
        "copies the live registry INTO an isolated tmp dir; never writes the live one"
    ),
    "coordinator/bin/publish.py::_synthetic_registry_manifest_overrides": (
        "writes the snippet-registry fixture `_snippets_dir / registry.toml` in a tmp plugin tree"
    ),
    "coordinator_core/benchmarks/machine_local_get_cost.py::_fixture": (
        "seeds a registry.local.toml inside a private tmp dir pointed at by MACHINE_LOCAL_REGISTRY_DIR"
    ),
    "coordinator_core/install/host_install_grok.py::_snapshot": (
        "REGISTRY_FILE there is grok's installed-plugins/registry.json, not a machine-local registry"
    ),
    "coordinator_core/install/host_install_grok.py::_restore": (
        "REGISTRY_FILE there is grok's installed-plugins/registry.json, not a machine-local registry"
    ),
    "coordinator_core/ops/repo_setup.py::_step_tripwires": (
        "only tests for a target repo's snippet registry.toml; the writes copy tripwire test templates"
    ),
    "coordinator_core/snippet_sync/verify.py::run": (
        "reads the snippet registry.toml; the writes rewrite snippet blocks in docs"
    ),
}


def _is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or name.startswith("test_")
        or name == "conftest.py"
        or rel.startswith("state/")
        or (parts[0] == "crates" and "cases" in parts[:-1])  # builders of the crates' recorded cases
        or rel == WRITER_FILE
    )


def _tracked_py() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],
        cwd=REPO,
        capture_output=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode("utf-8")
    return [p for p in out.split("\0") if p and not _is_test_path(p)]


def _parse(src: str) -> ast.AST | None:
    try:
        return ast.parse(src)
    except (SyntaxError, ValueError):
        return None


def _is_registry_str(node: ast.AST) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_is_registry_str(e) for e in node.elts)
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(_REGISTRY_NAME.search(node.value))


def _const_names(nodes: Iterable[ast.AST]) -> set[str]:
    """Names that one of `nodes` binds directly to a registry file-name string."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign) and _is_registry_str(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and node.value is not None and _is_registry_str(node.value):
            if isinstance(node.target, ast.Name):
                names.add(node.target.id)
    return names


def _exported(tree: ast.Module) -> list[ast.stmt]:
    """The statements whose names another module can reach: module level and class level."""
    return [s for top in tree.body for s in ([top] if not isinstance(top, ast.ClassDef) else top.body)]


def _reached_from_elsewhere(tree: ast.AST) -> set[str]:
    """Names this file takes from another module: imported, or read as an attribute."""
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    return imported | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}


def _str_value(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _open_writes(call: ast.Call) -> bool:
    func = call.func
    mode_pos = None
    if isinstance(func, ast.Name) and func.id == "open":
        mode_pos = 1
    elif isinstance(func, ast.Attribute) and func.attr == "open":
        mode_pos = 0
    if mode_pos is None:
        return False
    mode = None
    if len(call.args) > mode_pos:
        mode = _str_value(call.args[mode_pos])
    for kw in call.keywords:
        if kw.arg == "mode":
            mode = _str_value(kw.value)
    return bool(mode) and any(c in mode for c in "wax+")


def _is_write_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "atomic_write_bytes":
        return True
    if isinstance(func, ast.Attribute):
        if func.attr == "atomic_write_bytes" or func.attr in _PATH_WRITES:
            return True
        if isinstance(func.value, ast.Name):
            if func.value.id == "os" and func.attr in _OS_WRITES:
                return True
            if func.value.id == "shutil" and func.attr in _SHUTIL_WRITES:
                return True
    return _open_writes(call)


class _Scan(ast.NodeVisitor):
    def __init__(self, const_names: set[str]) -> None:
        self.const_names = const_names
        self.stack: list[str] = []
        self.refs: dict[str, bool] = {}
        self.writes: dict[str, list[int]] = {}

    def _scope(self) -> str:
        return self.stack[-1] if self.stack else "<module>"

    def _enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        doc = ast.get_docstring(node, clean=False)
        for child in node.body:
            if (
                doc is not None
                and child is node.body[0]
                and isinstance(child, ast.Expr)
                and isinstance(child.value, ast.Constant)
            ):
                continue
            self.visit(child)
        for deco in node.decorator_list:
            self.visit(deco)
        self.visit(node.args)
        self.stack.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter

    def visit_Constant(self, node: ast.Constant) -> None:
        if _is_registry_str(node):
            self.refs[self._scope()] = True

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.const_names:
            self.refs[self._scope()] = True

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in self.const_names:
            self.refs[self._scope()] = True
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_write_call(node):
            self.writes.setdefault(self._scope(), []).append(node.lineno)
        self.generic_visit(node)


def scan_source(src: str, rel: str, const_names: set[str] | None = None) -> list[tuple[str, str, int]]:
    """Return (path, function, first write line) for each function that references a registry file and writes."""
    tree = _parse(src)
    if tree is None:
        return []
    names = set(_SEED_CONST_NAMES) | _const_names(ast.walk(tree))
    names |= (const_names or set()) & _reached_from_elsewhere(tree)
    scan = _Scan(names)
    scan.visit(tree)
    return [
        (rel, fn, min(lines)) for fn, lines in sorted(scan.writes.items()) if scan.refs.get(fn) and lines
    ]


def _global_const_names(files: list[str]) -> set[str]:
    names: set[str] = set(_SEED_CONST_NAMES)
    for rel in files:
        text = (REPO / rel).read_text(encoding="utf-8", errors="replace")
        if "registry" not in text:
            continue
        tree = _parse(text)
        if tree is not None:
            names |= _const_names(_exported(tree))
    return names


def find_offenders() -> list[tuple[str, str, int]]:
    files = _tracked_py()
    consts = _global_const_names(files)
    hits: list[tuple[str, str, int]] = []
    for rel in files:
        path = REPO / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "registry" not in text and not any(c in text for c in consts):
            continue
        hits.extend(scan_source(text, rel, consts))
    return hits


def test_scanner_flags_synthetic_direct_write() -> None:
    src = (
        "from pathlib import Path\n"
        "def clobber(root):\n"
        "    (Path(root) / 'registry.local.toml').write_text('x')\n"
        "def other(root):\n"
        "    Path(root).write_text('x')\n"
        "def reader(root):\n"
        "    return (Path(root) / 'registry.local.toml').read_text()\n"
    )
    assert scan_source(src, "synthetic.py") == [("synthetic.py", "clobber", 3)]


def test_scanner_flags_constant_bound_name_and_open_mode() -> None:
    src = (
        "NAME = 'registry.toml'\n"
        "def w(p):\n"
        "    with open(p / NAME, 'w') as f:\n"
        "        f.write('x')\n"
        "def r(p):\n"
        "    with open(p / NAME) as f:\n"
        "        return f.read()\n"
    )
    assert scan_source(src, "synthetic.py") == [("synthetic.py", "w", 3)]


@pytest.mark.parametrize("src, flagged", [
    ("from m import WHERE\ndef w(p):\n    (p / WHERE).write_text('x')\n", True),
    ("import m\ndef w(p):\n    (p / m.WHERE).write_text('x')\n", True),
    ("WHERE = 'notes.md'\ndef w(p):\n    (p / WHERE).write_text('x')\n", False),
])
def test_a_name_of_another_module_counts_where_it_is_taken_from_there(src: str, flagged: bool) -> None:
    elsewhere = _const_names(_exported(ast.parse("WHERE = 'registry.toml'\ndef f():\n    settings = 'registry.toml'\n")))
    assert elsewhere == {"WHERE"}
    assert bool(scan_source(src, "synthetic.py", elsewhere)) is flagged


def test_no_direct_registry_write_outside_machine_local() -> None:
    hits = find_offenders()
    offenders = [h for h in hits if f"{h[0]}::{h[1]}" not in ALLOWLIST]
    assert not offenders, "direct registry write outside machine-local; use ml_replace_registry:\n" + "\n".join(
        f"  {p}:{ln} in {fn}()" for p, fn, ln in offenders
    )


def test_allowlist_has_no_stale_entries() -> None:
    live = {f"{p}::{fn}" for p, fn, _ in find_offenders()}
    stale = sorted(set(ALLOWLIST) - live)
    assert not stale, f"stale allowlist entries (function no longer flagged): {stale}"


@pytest.mark.parametrize("key", sorted(ALLOWLIST))
def test_allowlist_entries_carry_a_reason(key: str) -> None:
    assert "::" in key and ALLOWLIST[key].strip()
