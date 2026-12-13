"""`dispatch.reemit` is the one EM-facing re-emit route: it emits in-process through `dispatch.emit` and replies the run
script for the EM to start, inside the 500ms op bar and without a spawn."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

OP_NAME = "dispatch.reemit"
BAR_S = 0.5

_ASK_PARAMS = {"ask": "build the thing", "session_id": ""}


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _params_file(root: Path, params: dict = _ASK_PARAMS, name: str = "hand-params.json") -> Path:
    path = root / "scratch" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(params), encoding="utf-8")
    return path


def _call(root: Path, params: dict) -> dict:
    """The op through the registry at default params, keyed the way the engine keys it."""
    from coordinator_core.ipc import get_op_handler, resolve_op_repo_key

    handler = get_op_handler(OP_NAME)
    assert handler is not None, f"op {OP_NAME} is not registered (unknown op)"
    return handler(params, resolve_op_repo_key(OP_NAME, root))


def _script_of(root: Path, out: dict) -> Path:
    assert out.get("ok") is True, out
    script = Path(out["script_path"])
    return script if script.is_absolute() else root / script


def test_params_file_replies_ok_with_a_script_under_scratch_warp(tmp_path):
    root = _repo(tmp_path)
    out = _call(root, {"params_file": _params_file(root).as_posix()})
    script = _script_of(root, out)
    assert script.is_file()
    assert script.relative_to(root).parts[:2] == ("scratch", "warp")


def test_default_call_has_no_import_error_and_names_a_script_path(tmp_path):
    root = _repo(tmp_path)
    out = _call(root, {"params_file": _params_file(root).as_posix()})
    assert out.get("ok") is True and out.get("refusal") is None, out
    assert isinstance(out["script_path"], str) and out["script_path"].strip()


def test_handler_never_imports_the_removed_deferred_emit_script_writer():
    import ast

    from coordinator_core.ops.dispatch_emit import reemit

    tree = ast.parse(Path(reemit.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert "deferred_emit_script" not in (node.module or ""), node.lineno
            assert all(a.name != "write_deferred_script" for a in node.names), node.lineno
        elif isinstance(node, ast.Import):
            assert all("deferred_emit_script" not in a.name for a in node.names), node.lineno


def test_inline_params_reply_ok(tmp_path):
    root = _repo(tmp_path)
    out = _call(root, {"params": _ASK_PARAMS})
    assert _script_of(root, out).is_file()


@pytest.mark.skipif(os.name != "nt", reason="a backslash path only names a file on Windows")
def test_backslash_params_file_path_is_normalised(tmp_path):
    root = _repo(tmp_path)
    out = _call(root, {"params_file": str(_params_file(root)).replace("/", "\\")})
    assert _script_of(root, out).is_file()


def test_op_is_within_the_brightline_and_spawns_nothing(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    params = {"params_file": _params_file(root).as_posix()}
    _call(root, params)  # import and registration cost is not the op's
    spawned = []

    def no_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError("dispatch.reemit must not spawn a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    t0 = time.process_time()
    out = _call(root, params)
    process_s = time.process_time() - t0
    print(f"dispatch.reemit process_ms={process_s * 1000:.1f} spawns={len(spawned)}")
    assert out.get("ok") is True, out
    assert spawned == []
    assert process_s < BAR_S


def test_reply_names_the_emitted_run_and_its_fire_args(tmp_path):
    root = _repo(tmp_path)
    out = _call(root, {"params_file": _params_file(root).as_posix()})
    assert _script_of(root, out).name.startswith(str(out["run_id"]))
    assert isinstance(out["fire_args"], dict)


@pytest.mark.parametrize("params", [
    {"params_file": "scratch/does-not-exist.json"},
    {},
    {"params_file": ""},
])
def test_missing_or_unreadable_params_is_a_one_line_refusal(tmp_path, params):
    root = _repo(tmp_path)
    out = _call(root, params)
    assert out.get("ok") is False, out
    assert isinstance(out.get("refusal"), str) and out["refusal"] and "\n" not in out["refusal"]
