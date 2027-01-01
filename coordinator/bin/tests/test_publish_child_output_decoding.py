"""publish.py child output is decoded utf-8/replace and python children are spawned UTF-8."""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "publish.py"
_TREE = ast.parse(_SRC.read_text(encoding="utf-8"))


def _kw(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _subprocess_run_calls():
    for node in ast.walk(_TREE):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ):
            yield node


def test_every_text_mode_spawn_decodes_utf8_with_replace():
    offenders = []
    for call in _subprocess_run_calls():
        text = _kw(call, "text")
        if not (isinstance(text, ast.Constant) and text.value is True):
            continue
        enc, err = _kw(call, "encoding"), _kw(call, "errors")
        ok = (
            isinstance(enc, ast.Constant) and enc.value == "utf-8"
            and isinstance(err, ast.Constant) and err.value == "replace"
        )
        if not ok:
            offenders.append(call.lineno)
    assert not offenders, f"text=True spawns without utf-8/replace at lines {offenders}"


def _load_fn(name: str):
    fn = next(n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns: dict = {"os": os, "subprocess": subprocess}
    exec(compile(ast.Module([fn], []), str(_SRC), "exec"), ns)  # noqa: S102
    return ns[name]


def test_utf8_child_env_forces_utf8_and_keeps_environment():
    env = _load_fn("_utf8_child_env")()
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env.get("PATH") == os.environ.get("PATH")


def _is_utf8_env_call(node) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_utf8_child_env"


def _passes_utf8_env(tree: ast.AST, call: ast.Call) -> bool:
    """env= is `_utf8_child_env()`, inline or via a local bound only to that call.

    The local may otherwise be used only as `.setdefault(...)`'s receiver.
    """
    env = _kw(call, "env")
    if not isinstance(env, ast.Name):
        return _is_utf8_env_call(env)
    scope = next(
        f for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef) and any(n is call for n in ast.walk(f))
    )
    stores = [
        n for n in ast.walk(scope)
        if isinstance(n, ast.Name) and n.id == env.id and isinstance(n.ctx, ast.Store)
    ]
    helper_targets = [
        t for a in ast.walk(scope)
        if isinstance(a, ast.Assign) and _is_utf8_env_call(a.value)
        for t in a.targets
    ]
    permitted = [env] + [
        n.func.value for n in ast.walk(scope)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "setdefault"
    ]
    loads = [
        n for n in ast.walk(scope)
        if isinstance(n, ast.Name) and n.id == env.id and not isinstance(n.ctx, ast.Store)
    ]
    return (
        bool(stores)
        and all(s in helper_targets for s in stores)
        and all(n in permitted for n in loads)
    )


def _run_call_in(body: str):
    tree = ast.parse(f"def f():\n    {body}\n")
    call = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "run"
    )
    return tree, call


@pytest.mark.parametrize(
    "body",
    [
        "run(x, env=_utf8_child_env())",
        "e = _utf8_child_env()\n    run(x, env=e)",
        "e = _utf8_child_env()\n    e.setdefault('A', 'b')\n    run(x, env=e)",
    ],
)
def test_utf8_env_check_accepts_helper_env(body):
    assert _passes_utf8_env(*_run_call_in(body))


def test_python_child_spawns_pass_utf8_env():
    children = [
        n for n in ast.walk(_TREE)
        if isinstance(n, ast.Call) and n.args
        and isinstance(n.args[0], ast.Call) and getattr(n.args[0].func, "id", "") == "_child_argv"
    ]
    assert len(children) == ast.unparse(_TREE).count("_child_argv(") - 1  # every use but its def is a spawn
    assert children
    for call in children:
        assert _passes_utf8_env(_TREE, call), f"spawn at line {call.lineno} lacks the utf-8 env"


@pytest.mark.parametrize(
    "body",
    [
        "run(x)",
        "run(x, env=dict(os.environ))",
        "e = dict(os.environ)\n    run(x, env=e)",
        "e = _utf8_child_env()\n    e = {}\n    run(x, env=e)",
        "e = _utf8_child_env()\n    e.update(os.environ)\n    run(x, env=e)",
        "e = _utf8_child_env()\n    e |= os.environ\n    run(x, env=e)",
        "e = _utf8_child_env()\n    e['PYTHONUTF8'] = '0'\n    run(x, env=e)",
        "e = _utf8_child_env()\n    del e['PYTHONUTF8']\n    run(x, env=e)",
        "e = _utf8_child_env()\n    f = e\n    f.update(os.environ)\n    run(x, env=e)",
        "e = _utf8_child_env()\n    mutate(e)\n    run(x, env=e)",
    ],
)
def test_utf8_env_check_refuses_other_env_sources(body):
    assert not _passes_utf8_env(*_run_call_in(body))
