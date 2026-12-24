"""A repo path written for another platform is refused, never read as relative to the engine's cwd."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from coordinator_core import ipc
from coordinator_core.invoke.__main__ import _dispatch_argv

_FOREIGN = (
    ["/home/someone/dev/repo", "/Users/someone/repo"]
    if os.name == "nt"
    else ["C:\\repo", "x:/repo", "\\\\server\\share\\repo"]  # abs-path-ok: carve-out=foreign-repo-path-fixture
)


@pytest.mark.parametrize("raw", _FOREIGN)
def test_foreign_origin_and_caller_cwd_resolve_to_nothing(raw, monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    assert ipc.resolve_request_repo({"_origin_worktree": raw}) is None
    assert ipc.resolve_caller_cwd({"_caller_cwd": raw}) is None
    assert list(tmp_path.iterdir()) == []


def test_native_and_relative_paths_still_resolve(tmp_path) -> None:
    assert ipc.resolve_request_repo({"_origin_worktree": str(tmp_path)}) == tmp_path.resolve()
    assert ipc.resolve_caller_cwd({"_caller_cwd": str(tmp_path)}) == tmp_path
    assert ipc.foreign_platform_path_refusal("relative/dir") is None


def test_dispatch_refuses_a_foreign_origin_in_plain_words(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)

    async def _handler(params, repo_root=None) -> None:
        raise AssertionError("handler ran")

    monkeypatch.setitem(ipc._REGISTRY, "test.needs_repo", _handler)

    def _key(method, request_repo) -> None:
        assert request_repo is None
        raise ValueError("requires _origin_worktree")

    monkeypatch.setattr(ipc, "resolve_op_repo_key", _key)
    reply = asyncio.run(ipc._dispatch_message_impl(
        {"jsonrpc": "2.0", "id": 1, "method": "test.needs_repo", "params": {}, "_origin_worktree": _FOREIGN[0]}
    ))
    assert "not an absolute path on this platform" in reply["error"]["message"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("argv", [
    ["ceremony.commit_v2", "{}", "--repo", _FOREIGN[0]],
    ["dispatch.emit", "{}", "--repo", _FOREIGN[0]],
    ["ceremony.commit_v2", json.dumps({"repo": _FOREIGN[0]})],
    ["ceremony.commit_v2", json.dumps({"cwd": _FOREIGN[0]})],
])
def test_command_line_refuses_a_foreign_repo_before_joining_it(argv, tmp_path) -> None:
    _out, err, code = _dispatch_argv(argv, str(tmp_path), allow_warm=False)
    assert code != 0
    assert "not an absolute path on this platform" in err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("raw, native", [
    ("/c/dev/x", "C:/dev/x"),
    ("/C/dev/x", "C:/dev/x"),
    ("/c/", "C:/"),
    ("/c", "C:/"),
    ("/q/dev/x", None),
    ("/home/someone/repo", None),
    ("/Users/someone/repo", None),
    ("/", None),
    ("/1/x", None),
])
def test_windows_translates_git_bash_drive_paths_and_refuses_the_rest(raw, native, monkeypatch) -> None:
    monkeypatch.setattr(ipc, "_on_windows", lambda: True)
    monkeypatch.setattr(ipc, "_drive_exists", lambda letter: letter.upper() == "C")
    assert ipc.native_repo_path(raw) == (native or raw)
    assert (ipc.foreign_platform_path_refusal(raw) is None) == (native is not None)


@pytest.mark.skipif(os.name == "nt", reason="/c/dev/x is a drive path on Windows")
def test_posix_keeps_a_one_letter_top_folder() -> None:
    assert ipc.native_repo_path("/c/dev/x") == "/c/dev/x"
    assert ipc.foreign_platform_path_refusal("/c/dev/x") is None


@pytest.mark.skipif(os.name != "nt", reason="needs a real Windows drive")
def test_git_bash_spelling_resolves_to_the_real_folder(tmp_path) -> None:
    real = tmp_path.resolve()
    spelled = f"/{real.drive[0].lower()}{real.as_posix()[2:]}"
    assert ipc.resolve_request_repo({"_origin_worktree": spelled}) == real
    assert ipc.resolve_caller_cwd({"_caller_cwd": spelled}) == real
