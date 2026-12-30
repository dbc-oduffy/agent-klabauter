#!/usr/bin/env python3
"""Mint a nonce, send it to `<to>` through unimatrix-send at default arguments, and print the sender's verdict.

    unimatrix-nonce-probe.py <to> [--timeout SECONDS]

Prints `nonce: <n>` (the recipient echoes it back to confirm injection), `sender-exit: <rc>`, the sender's
own status line, and the newest deliveries.jsonl row written since the send. Exit 0 only when the sender
itself exited 0; exit 2 when the settings-home key is unset (`missing-settings`). The probe never judges
recipient receipt: only the recipient echoing the nonce proves that.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def _roster() -> "ModuleType":
    """The sibling roster module, which owns settings-home resolution."""
    spec = importlib.util.spec_from_file_location("unimatrix_roster_nonce_probe", HERE / "unimatrix-roster.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def newest_delivery_row(path: Path, since: float) -> "dict | None":
    """The last deliveries.jsonl row stamped at or after `since`, or None when the journal is absent or has none."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("at"), (int, float)) and row["at"] >= since:
            return row
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="unimatrix-nonce-probe.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("to", help="recipient name as unimatrix-send --list shows it, e.g. <repo>-e7.Mac-mini")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the send to finish")
    args = parser.parse_args(argv)
    roster = _roster()
    try:
        home = roster.settings_home()
    except roster.MissingSettingsError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    # invariant: a falsifier records the box-qualified peer it bound, so a reply from that peer on another box verifies (e4c174).
    try:
        to = roster.resolve_peer_binding(args.to)["peer"]
    except roster.PeerBindingError as exc:
        to = args.to
        print(f"bound-peer: unresolved ({exc}); sending to {to}")
    else:
        print(f"bound-peer: {to}")
    nonce = f"nonce-{uuid.uuid4().hex[:8]}"
    started = time.time() - 1
    text = f"{nonce}: unimatrix nonce probe; reply with this nonce to confirm you received it"
    try:
        done = subprocess.run([_python(), str(HERE / "unimatrix-send.py"), "--to", to, text],
                              capture_output=True, text=True, timeout=args.timeout, creationflags=NO_CONSOLE)
    except subprocess.TimeoutExpired:
        print(f"nonce: {nonce}")
        print(f"sender-exit: timeout after {args.timeout:.0f}s; delivery unknown")
        return 1
    print(f"nonce: {nonce}")
    print(f"sender-exit: {done.returncode}")
    print(f"sender-status: {(done.stdout or done.stderr).strip() or '(no output)'}")
    row = newest_delivery_row(home / "unimatrix" / "deliveries.jsonl", started)
    print(f"delivery-row: {json.dumps(row, sort_keys=True) if row else 'none since the send'}")
    return 0 if done.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
