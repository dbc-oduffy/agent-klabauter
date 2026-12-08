"""Guard: a runtime message that names the live MCP server must not use the doc placeholder."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLACEHOLDER = "example-" + "retrieval-repo"
_EMITTERS = {"print", "eprint", "warn", "write", "error", "warning", "info", "debug", "exit"}


def _emitter_name(call: ast.Call) -> str:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def placeholder_messages(source: str) -> list[tuple[int, str]]:
    """(line, text) of every string constant inside an emitter call (print, stderr write, logger) naming the placeholder."""
    hits: list[tuple[int, str]] = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or _emitter_name(call) not in _EMITTERS:
            continue
        for arg in [*call.args, *(k.value for k in call.keywords)]:
            for node in ast.walk(arg):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and PLACEHOLDER in node.value:
                    hits.append((node.lineno, node.value))
    return hits


def _runtime_sources():
    for base in (ROOT / "coordinator" / "bin", ROOT / "coordinator_core"):
        for path in base.rglob("*.py"):
            parts = path.relative_to(ROOT).parts
            if "tests" in parts or path.name.startswith("test_"):
                continue
            yield path


def test_no_runtime_message_names_the_server_by_the_placeholder():
    offenders = []
    for path in _runtime_sources():
        try:
            text = path.read_text(encoding="utf-8")
            hits = placeholder_messages(text)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        offenders.extend(f"{path.relative_to(ROOT)}:{line}: {msg}" for line, msg in hits)
    assert not offenders, "runtime messages name the placeholder instead of MCP_SERVER_NAME:\n" + "\n".join(offenders)


def test_guard_fails_on_a_planted_placeholder_message():
    planted = f'import sys\nprint(f"Codex runtime: {PLACEHOLDER} MCP {{x}}")\nsys.stderr.write("{PLACEHOLDER} down")\n'
    assert [line for line, _ in placeholder_messages(planted)] == [2, 3]


def test_guard_ignores_docstrings_comments_and_non_emitter_data():
    clean = f'"""{PLACEHOLDER} doc"""\n# {PLACEHOLDER}\nDATA = {{"description": "{PLACEHOLDER}"}}\nprint("example-retrieval-repo ok")\n'
    assert placeholder_messages(clean) == []
