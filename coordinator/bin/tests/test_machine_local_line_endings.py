"""Tests that machine-local registry edits preserve the file's existing line endings.

Loads `_machine_local.py` from its file path and drives `main()` in-process against
a tmp_path registry.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_spec = importlib.util.spec_from_file_location("_machine_local_eol_under_test", _IMPL)
_ml = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _ml
_spec.loader.exec_module(_ml)

_LINES = [
    "schema = 1",
    "",
    "[repos]",
    "alpha = '/a'",
    "beta = '/b'",
]


class _R:
    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _run(sandbox: Path, argv: list[str]) -> _R:
    env = {k: v for k, v in os.environ.items() if not k.startswith("REPO_")}
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(sandbox)
    old_env, old_argv = dict(os.environ), sys.argv
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        os.environ.clear()
        os.environ.update(env)
        sys.argv = ["machine-local"] + argv
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = _ml.main()
                if isinstance(result, int):
                    code = result
            except SystemExit as exc:
                c = exc.code
                code = 0 if c is None else (c if isinstance(c, int) else 1)
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        sys.argv = old_argv
    return _R(code, out.getvalue(), err.getvalue())


def _sandbox(tmp_path: Path, raw: bytes) -> Path:
    (tmp_path / "registry.toml").write_bytes(b"schema = 1\n")
    (tmp_path / "registry.local.toml").write_bytes(raw)
    return tmp_path


def _local(sb: Path) -> bytes:
    return (sb / "registry.local.toml").read_bytes()


def _join(lines: list[str], endings: list[str]) -> bytes:
    return "".join(l + e for l, e in zip(lines, endings)).encode("utf-8")


def _set(sb: Path, key: str, value: str) -> None:
    r = _run(sb, ["set", key, value])
    assert r.returncode == 0, r.stderr


def test_crlf_file_gains_entry_with_only_added_lines_differing(tmp_path):
    before = _join(_LINES, ["\r\n"] * len(_LINES))
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.gamma", "/g")
    after = _local(sb)
    assert b"\n" not in after.replace(b"\r\n", b"")
    assert b"\r" not in after.replace(b"\r\n", b"")
    old_lines = before.split(b"\r\n")
    new_lines = after.split(b"\r\n")
    assert [l for l in new_lines if l not in old_lines]
    for l in old_lines:
        assert l in new_lines
    assert tomllib.loads(after.decode("utf-8"))["repos"]["gamma"] == "/g"
    assert tomllib.loads(after.decode("utf-8"))["repos"]["alpha"] == "/a"


def test_lf_file_stays_lf(tmp_path):
    before = _join(_LINES, ["\n"] * len(_LINES))
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.gamma", "/g")
    after = _local(sb)
    assert b"\r" not in after
    assert after.startswith(before.rstrip(b"\n").split(b"[repos]")[0])
    assert tomllib.loads(after.decode("utf-8"))["repos"]["gamma"] == "/g"


def test_crlf_set_changed_in_place_keeps_crlf_and_untouched_bytes(tmp_path):
    before = _join(_LINES, ["\r\n"] * len(_LINES))
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.alpha", "/changed")
    after = _local(sb)
    assert after.count(b"\r\n") == after.count(b"\n") == len(_LINES)
    assert after.split(b"\r\n")[0:3] == before.split(b"\r\n")[0:3]
    assert after.split(b"\r\n")[4] == before.split(b"\r\n")[4]


def test_crlf_unset_keeps_crlf(tmp_path):
    before = _join(_LINES, ["\r\n"] * len(_LINES))
    sb = _sandbox(tmp_path, before)
    r = _run(sb, ["unset", "repos.alpha"])
    assert r.returncode == 0, r.stderr
    after = _local(sb)
    assert after.count(b"\r\n") == after.count(b"\n")
    assert b"alpha" not in after
    assert b"beta = '/b'\r\n" in after


def test_mixed_file_keeps_each_ending_and_new_lines_follow_dominant(tmp_path):
    endings = ["\r\n", "\n", "\r\n", "\r\n", "\n"]
    before = _join(_LINES, endings)
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.gamma", "/g")
    after = _local(sb)
    assert after.startswith(before[: before.index(b"beta")])
    assert after.startswith(b"schema = 1\r\n\n[repos]\r\nalpha = '/a'\r\n")
    assert b"beta = '/b'\n" in after
    gamma_line = [p for p in after.split(b"\n") if b"gamma" in p][0]
    assert gamma_line.endswith(b"\r")
    assert tomllib.loads(after.decode("utf-8"))["repos"]["gamma"] == "/g"


def test_mixed_file_lf_dominant_new_lines_are_lf(tmp_path):
    endings = ["\n", "\r\n", "\n", "\n", "\n"]
    before = _join(_LINES, endings)
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.gamma", "/g")
    after = _local(sb)
    assert b"schema = 1\n\r\n[repos]\n" in after
    gamma_line = [p for p in after.split(b"\n") if b"gamma" in p][0]
    assert not gamma_line.endswith(b"\r")
    assert after.count(b"\r") == 1


def test_unterminated_final_line_stays_unterminated_when_untouched(tmp_path):
    before = "schema = 1\r\n[repos]\r\nalpha = '/a'\r\n".encode("utf-8")
    sb = _sandbox(tmp_path, before)
    _set(sb, "repos.beta", "/b")
    after = _local(sb)
    assert after.startswith(before)
    assert after.endswith(b"\r\n")


def test_restore_line_endings_unit_tie_and_empty_use_lf():
    assert _ml._restore_line_endings(b"", "a = 1\n") == b"a = 1\n"
    old = b"a = 1\r\nb = 2\n"
    assert _ml._restore_line_endings(old, "a = 1\nb = 2\nc = 3\n") == b"a = 1\r\nb = 2\nc = 3\n"


def test_write_registry_file_is_atomic_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "registry.local.toml"
    target.write_bytes(b"schema = 1\r\n")
    assert _ml._write_registry_file(str(target), "schema = 1\nx = 2\n", False) == 0
    assert target.read_bytes() == b"schema = 1\r\nx = 2\r\n"
    assert [p.name for p in tmp_path.iterdir()] == ["registry.local.toml"]


def test_new_file_is_written_lf(tmp_path):
    target = tmp_path / "registry.local.toml"
    assert _ml._write_registry_file(str(target), "schema = 1\n", True) == 0
    assert target.read_bytes() == b"schema = 1\n"


_DUP_LINES = [
    "schema = 1",
    "\"repos.content_root\" = '/old/flat/content'  # set 2026-12-06",
    "",
    "[repos]",
    "content_root = '/old/leaf/content'",
    "other = '/keep/me'",
]


def _dup(ending: str) -> bytes:
    return _join(_DUP_LINES, [ending] * len(_DUP_LINES))


def _untouched(after: bytes, ending: bytes) -> None:
    for keep in (b"schema = 1", b"[repos]", b"other = '/keep/me'"):
        assert keep + ending in after


@pytest.mark.parametrize("ending", ["\r\n", "\n"])
def test_duplicate_update_via_cmd_set_keeps_endings_and_both_sites(tmp_path, ending):
    # Both definitions stay updated: existing 9b54b8 duplicate-update behaviour, pinned not changed here.
    sb = _sandbox(tmp_path, _dup(ending))
    _set(sb, "repos.content_root", "/new")
    after = _local(sb)
    e = ending.encode()
    assert after.count(e) == after.count(b"\n")
    if ending == "\n":
        assert b"\r" not in after
    else:
        assert after.count(b"\r\n") == after.count(b"\n")
    _untouched(after, e)
    assert after.count(b"/new") == 2
    parsed = tomllib.loads(after.decode("utf-8"))
    assert parsed["repos"]["content_root"] == "/new"


@pytest.mark.parametrize("ending", ["\r\n", "\n"])
def test_duplicate_unset_via_cmd_unset_keeps_endings_and_removes_both(tmp_path, ending):
    sb = _sandbox(tmp_path, _dup(ending))
    r = _run(sb, ["unset", "repos.content_root"])
    assert r.returncode == 0, r.stderr
    after = _local(sb)
    e = ending.encode()
    assert b"content_root" not in after
    assert after.count(e) == after.count(b"\n")
    if ending == "\r\n":
        assert after.count(b"\r\n") == after.count(b"\n")
    else:
        assert b"\r" not in after
    _untouched(after, e)
