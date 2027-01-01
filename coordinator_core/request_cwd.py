"""The folder of the call being served, for code that several calls run at once in one process.

A pool worker and a cold run stand in their caller's folder. The warm server answers guard questions in its
own process, several at a time, and cannot move: it binds each question's folder here instead."""

from __future__ import annotations

import contextvars
import os

# contextlib and typing stay off the import path: ipc loads this module at every cold start
# (benchmarks/import-budget-manifest.json).
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Optional

_CWD: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("request_cwd", default=None)


def current() -> str:
    """The bound folder, else the process's own."""
    return _CWD.get() or os.getcwd()


def or_bound(cwd: Optional[str]) -> Optional[str]:
    """`cwd` as an absolute folder of the call: the bound one when `cwd` is empty, joined to it when relative.
    Unchanged when nothing is bound."""
    bound = _CWD.get()
    if bound is None:
        return cwd
    return os.path.join(bound, cwd) if cwd else bound


class bind:
    """`with bind(cwd):` makes `cwd` the call's folder; a value that is no absolute path binds nothing."""

    __slots__ = ("_cwd", "_token")

    def __init__(self, cwd: Optional[str]) -> None:
        self._cwd = cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None

    def __enter__(self) -> None:
        self._token = _CWD.set(self._cwd)

    def __exit__(self, *_exc) -> None:
        _CWD.reset(self._token)
