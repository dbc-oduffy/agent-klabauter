#!/usr/bin/env python3
"""Vibe adapter for the unimatrix peer router: spool delivery into a live Vibe session.

Thin CLI wrapper + re-export facade over `_unimatrix.adapters.vibe`. Delivery is
spool-based: the pre_agent drain hook (unimatrix-vibe-hook-preagent-drain.py) hands the
message to the session at its next turn, so no cwd argument is needed.
"""
from __future__ import annotations

import asyncio
import importlib
import os
import sys

_VIBE = None


def _ensure_pkg():
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)


def _vibe():
    global _VIBE
    if _VIBE is None:
        _ensure_pkg()
        _VIBE = importlib.import_module("_unimatrix.adapters.vibe")
    return _VIBE


def __getattr__(name):
    return getattr(_vibe(), name)


async def deliver_and_wake(session_id, text, *, from_=None, **wake_kwargs) -> str:
    """Spool one message for `session_id`, then wake it via the adapter's `wake`; the receipt names the outcome."""
    receipt = await _vibe().VibeAdapter().deliver({"target": session_id}, text, from_=from_)
    if receipt.startswith("delivery failed"):
        return receipt
    result = _vibe().wake(session_id, **wake_kwargs)
    return receipt + (f" Vibe woken (pid {result['pid']})." if result["woke"] else f" Not woken: {result['reason']}.")


def main(argv=None) -> int:
    """`unimatrix-peer-vibe.py <session-id> <text>`: one spool line, then a wake; or a failure string."""
    argv = sys.argv[1:] if argv is None else list(argv)
    if len(argv) != 2:
        sys.exit("usage: unimatrix-peer-vibe.py <session-id> <text>")
    print(asyncio.run(deliver_and_wake(argv[0], argv[1])))
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-peer-vibe [-h]\nunimatrix Vibe peer")
        raise SystemExit(0)
    sys.exit(main())
