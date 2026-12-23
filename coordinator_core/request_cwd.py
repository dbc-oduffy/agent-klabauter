"""The folder of the call being served, for code that several calls run at once in one process.

A pool worker and a cold run stand in their caller's folder. The warm server answers guard questions in its
own process, several at a time, and cannot move: it binds each question's folder here instead."""

from __future__ import annotations

import contextlib
import contextvars
import os
from typing import Iterator, Optional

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


@contextlib.contextmanager
def bind(cwd: Optional[str]) -> Iterator[None]:
    token = _CWD.set(cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None)
    try:
        yield
    finally:
        _CWD.reset(token)
