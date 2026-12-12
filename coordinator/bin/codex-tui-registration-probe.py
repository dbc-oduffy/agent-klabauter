#!/usr/bin/env python3
"""Report whether a Codex thread has a connected loopback codex_tui registration on its app-server.

Usage: codex-tui-registration-probe.py [--sock PATH] [--raw] <thread-id>   (--help prints this text)

Asks the app-server the router's own question (unimatrix-peer-codex.py :: _sender_tui_registration):
mcpServerStatus/list for serverName codex_tui on the thread.

Output and exit code:
  connected <httpOrigin>   exit 0  the thread has a connected loopback codex_tui registration
  absent                   exit 1  the app-server answered and the thread has none
  unreachable: <reason>    exit 2  the socket could not be reached or initialized

--sock defaults to $CODEX_APP_SERVER_SOCK, else the Codex default control socket.
--raw first prints the raw mcpServerStatus/list reply as JSON.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXIT_CONNECTED, EXIT_ABSENT, EXIT_UNREACHABLE = 0, 1, 2


def load_sibling(name: str) -> object:
    """Import a sibling script in coordinator/bin by its dashed file name."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def probe(sock, thread_id, raw=False, pcx=None) -> tuple[int, str]:
    """Return (exit code, one-line verdict) for `thread_id` on the app-server at `sock`."""
    pcx = pcx or load_sibling("unimatrix-peer-codex")
    try:
        ws = await pcx.WsClient.connect(sock, path="/rpc")
    except (OSError, EOFError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
        return EXIT_UNREACHABLE, f"unreachable: {type(exc).__name__}: {exc}"
    try:
        try:
            await pcx._initialize_native(ws)
        except (OSError, EOFError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
            return EXIT_UNREACHABLE, f"unreachable: initialize failed: {type(exc).__name__}: {exc}"
        if raw:
            try:
                reply = await asyncio.wait_for(
                    ws.call("mcpServerStatus/list", {"threadId": thread_id, "serverName": "codex_tui"}), 2)
                print(json.dumps(reply, indent=2, sort_keys=True))
            except (OSError, EOFError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
                print(f"raw reply unavailable: {type(exc).__name__}: {exc}")
        row = await pcx._sender_tui_registration(ws, thread_id)
    finally:
        try:
            await ws.close()
        except (OSError, EOFError, RuntimeError):
            pass
    if row is None:
        return EXIT_ABSENT, "absent"
    return EXIT_CONNECTED, f"connected {row['httpOrigin']}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="codex-tui-registration-probe.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("thread_id", help="Codex thread id to probe")
    parser.add_argument("--sock", help="app-server control socket (default: peer-codex socket_path())")
    parser.add_argument("--raw", action="store_true", help="print the raw mcpServerStatus/list reply first")
    args = parser.parse_args(argv)
    pcx = load_sibling("unimatrix-peer-codex")
    sock = args.sock or pcx.socket_path()
    code, line = asyncio.run(probe(sock, args.thread_id, raw=args.raw, pcx=pcx))
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
