#!/usr/bin/env python3
"""Round-trip probe: does a frame written to a same-box Codex peer's stamped endpoint start a turn and come back?

Usage: unimatrix-codex-reply-roundtrip.py [--json] [--peer NAME] [--timeout SECONDS] [--close-timeout SECONDS]
                                          [--endpoint-dir DIR]   (--help prints this text)

The probe asks the router (ctl `list`) for a live same-box Codex peer, resolves its endpoint through
peer_endpoint(), opens a probe-owned reply listener registered as a Claude-style session, writes one
SendMessage-shaped NDJSON frame carrying a nonce to the peer's endpoint as the real client does (one line,
no auth frame, half-close, then wait for the server to close the connection; the client reads no response
line), and waits for the Codex to answer the probe.

It prints one JSON object {endpoint_listening, written, server_closed, server_close_s, turn_started,
turn_started_s, reply_received, ...}. `written` means the frame was sent; `server_closed` means the endpoint
closed the connection inside --close-timeout (default 5s, the client's send timeout), so a false
"Timed out sending" fails stage `close` here. Only both `server_closed` and `reply_received` (the
nonce came back through the listener) pass. Exit 0 on a pass, 1 on a failed check, 2 on a typed refusal
(no router, no same-box Codex peer, bad arguments).
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import importlib.util
import json
import os
import signal
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPLY_TIMEOUT = 90.0
CLIENT_CLOSE_TIMEOUT_S = 5.0  # external-constraint: Claude Code SendMessage gives up on a cc-msg uds send after ~5s (measured: 4s ok, 5s timed out)
POLL_S = 1.0
LISTEN_PROBE_S = 3.0


class Refusal(Exception):
    """A typed refusal: the probe cannot run here (no router, no same-box Codex peer)."""

    def __init__(self, reason, detail="") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _load_router() -> object:
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_probe", HERE / "unimatrix-peer-router.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def probe_text(probe_name, nonce) -> str:
    """The request the Codex peer receives: answer the probe by name and quote the nonce."""
    return (f"Round-trip probe {nonce}. Answer it by running `unimatrix-send --to {probe_name} "
            f"'probe-reply {nonce}'` once, quoting {nonce} exactly. Do nothing else.")


def pick_peer(listing, local_box_id, box_id, want=None) -> str:
    """The name of a live same-box Codex peer in a router `list` answer, else Refusal(no_same_box_codex_peer).

    `want` names one peer; a peer the router lists as ready is preferred over one it merely lists."""
    details = listing.get("details") if isinstance(listing, dict) else None
    peers = listing.get("peers") if isinstance(listing, dict) else None
    if not isinstance(details, dict) or not isinstance(peers, list):
        raise Refusal("router_listing_malformed", "no peers/details in the list answer")
    ready = listing.get("ready") or []
    cands = []
    for name in sorted(peers):
        row = details.get(name)
        if not isinstance(row, dict) or row.get("vendor") != "codex":
            continue
        if box_id(row.get("box") or local_box_id) != local_box_id:
            continue
        if want and name != want:
            continue
        cands.append(name)
    if not cands:
        raise Refusal("no_same_box_codex_peer", f"want={want!r}" if want else "router lists none")
    cands.sort(key=lambda n: n not in ready)
    return cands[0]


def _unix_exchange(endpoint, data, close_timeout) -> tuple:
    """Send `data`, half-close, wait for the server to close within `close_timeout`.

    Returns (response, closed): any bytes the server wrote before closing (the real client ignores them)
    and whether the server closed the connection in time."""
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(10)
        s.connect(endpoint)
        s.sendall(data)
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError as exc:
            if exc.errno != errno.ENOTCONN:
                raise
        end = time.monotonic() + close_timeout
        buf = b""
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return buf, False
            s.settimeout(left)
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                return buf, False
            except ConnectionResetError:
                return buf, True
            if not chunk:
                return buf, True
            buf += chunk
    finally:
        s.close()


def _written_refusal(response) -> str:
    """The error of a `{"ok": false, ...}` line the endpoint wrote before closing, else ''; a refusal also closes the socket."""
    for line in (response or b"").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("ok") is False:
            return str(row.get("error") or "refused")
    return ""


def judge_close(closed, elapsed) -> dict:
    """Classify the send as the real client does: success is only the server closing inside the timeout."""
    if closed:
        return {"server_closed": True, "server_close_s": round(elapsed, 2), "close_error": None}
    return {"server_closed": False, "server_close_s": None,
            "close_error": "server did not close the connection within the client timeout"}


class RouterEnv:
    """The probe's live seams, backed by the router module: ctl listing, endpoints, the listener, the write."""

    def __init__(self, router, endpoint_dir=None) -> None:
        self.r = router
        self.endpoint_dir = endpoint_dir
        self.listing = None

    def list_peers(self) -> dict:
        ctl = self.r.endpoint_path(self.r.ROUTER_ENDPOINT_SEED, self.endpoint_dir)
        try:
            self.listing = self.r.request_line(ctl, {"op": "list", "as": "cli"}, timeout=15)
        except (OSError, ValueError) as exc:
            raise Refusal("router_unreachable", f"{type(exc).__name__}: {exc}") from exc
        return self.listing

    def local_box(self) -> str:
        return self.r._contract().local_box()

    def box_id(self, value) -> str:
        return self.r._contract().box_id(value)

    def peer_endpoint(self, name) -> str:
        return self.r.peer_endpoint(name, self.endpoint_dir)

    def pending(self, name) -> int | None:
        try:
            row = self.list_peers()
            return int((row.get("codex_pending") or {}).get(name, {}).get("pending", 0))
        except (Refusal, ValueError, TypeError, AttributeError):
            return None

    def is_listening(self, endpoint) -> bool:
        """True when something accepts a connection at `endpoint` (a bare newline is the face's liveness probe)."""
        try:
            if self.r._transport().is_pipe(endpoint):
                self.r._transport().pipe_exchange(endpoint, b"\n", LISTEN_PROBE_S, 0.2)
                return True
            s = socket.socket(socket.AF_UNIX)
            try:
                s.settimeout(LISTEN_PROBE_S)
                s.connect(endpoint)
                s.sendall(b"\n")
            finally:
                s.close()
            return True
        except Exception:
            return False

    def open_listener(self, nonce) -> "ReplyListener":
        return ReplyListener(self.r, nonce, self.endpoint_dir)

    def write_frame(self, listener, endpoint, text, close_timeout=CLIENT_CLOSE_TIMEOUT_S) -> dict:
        """Write one SendMessage-shaped frame from the listener's address to `endpoint` as the client does.

        The client writes one NDJSON line with no auth frame, half-closes, then waits up to `close_timeout`
        for the server to close. Returns {server_closed, server_close_s, close_error}; raises on a failed
        connect. A Windows pipe endpoint keeps the authenticated write and counts a return inside the timeout
        as closed."""
        contract = self.r._contract()
        frame = contract.build_frame(listener.endpoint, listener.name, text, from_box=self.local_box())
        data = self.r._wire_frame(frame) + b"\n"
        started = time.monotonic()
        if self.r._transport().is_pipe(endpoint):
            data = self.r._roster().authenticated_data(endpoint, data, str(self.r._roster().sessions_dir()))
            line = self.r._transport().pipe_exchange(endpoint, data, close_timeout, close_timeout)
            closed = bool(line) and time.monotonic() - started < close_timeout
        else:
            response, closed = _unix_exchange(endpoint, data, close_timeout)
            refusal = _written_refusal(response)
            if refusal:
                raise RuntimeError(f"endpoint refused the frame: {refusal}")
        return judge_close(closed, time.monotonic() - started)


class ReplyListener:
    """A probe-owned listener registered as a Claude-style session; `reply_received` flips when the nonce arrives."""

    def __init__(self, router, nonce, endpoint_dir=None) -> None:
        self.r, self.nonce = router, nonce
        self.name = f"codex-roundtrip-probe-{nonce[:8]}"
        self.endpoint = router.endpoint_path(f"unimatrix-probe-{nonce}", endpoint_dir)
        self.reply_received = threading.Event()
        self._ready = threading.Event()
        self._failure = None
        self._loop = None
        self._stop = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(10) or self._failure:
            self.close()
            raise Refusal("reply_listener_failed", str(self._failure or "listener did not start"))

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self._failure = exc
            self._ready.set()

    async def _serve(self) -> None:
        r = self.r
        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        reg = r.Registration(self.name, self.endpoint, str(r._roster().sessions_dir()), vendor="claude")

        async def forward(req) -> dict:
            frame = req.get("frame") if isinstance(req, dict) else None
            content = ((frame or {}).get("message") or {}).get("content", "") if isinstance(frame, dict) else ""
            if self.nonce in str(content):
                self.reply_received.set()
            return {"ok": True}

        server = await r.start_private_server(r.face_handler(reg, forward), self.endpoint)
        reg.write()
        self._ready.set()
        try:
            await self._stop.wait()
        finally:
            server.close()
            r._unlink(self.endpoint)
            for path in (reg.entry, reg.key):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def close(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)


def run_probe(env, peer=None, reply_timeout=DEFAULT_REPLY_TIMEOUT, sleep=time.sleep, clock=time.monotonic,
              close_timeout=CLIENT_CLOSE_TIMEOUT_S) -> dict:
    """Run one round trip; returns the result dict. Raises Refusal when the probe cannot run at all.

    `server_closed` needs the endpoint to close the connection within `close_timeout`; a late or missing
    close fails stage `close` even when the reply arrives afterwards."""
    listing = env.list_peers()
    name = pick_peer(listing, env.box_id(env.local_box()), env.box_id, peer)
    endpoint = env.peer_endpoint(name)
    nonce = uuid.uuid4().hex
    result = {"peer": name, "endpoint": endpoint, "nonce": nonce, "endpoint_listening": False,
              "written": False, "server_closed": False, "server_close_s": None, "turn_started": False,
              "turn_started_s": None, "reply_received": False, "failed_stage": None, "error": None}
    result["endpoint_listening"] = bool(env.is_listening(endpoint))
    if not result["endpoint_listening"]:
        result["failed_stage"] = "endpoint_listening"
        return result
    listener = env.open_listener(nonce)
    try:
        baseline = env.pending(name) or 0
        start = clock()
        try:
            sent = env.write_frame(listener, endpoint, probe_text(listener.name, nonce), close_timeout)
        except Exception as exc:
            result.update(failed_stage="written", error=f"{type(exc).__name__}: {exc}")
            return result
        result["written"] = True
        sent = sent if isinstance(sent, dict) else {}
        result.update(server_closed=bool(sent.get("server_closed")), server_close_s=sent.get("server_close_s"))
        if not result["server_closed"]:
            result["error"] = sent.get("close_error") or "server did not close the connection"
        ack_stage = None if result["server_closed"] else "close"
        seen_queued = False
        while True:
            elapsed = clock() - start
            if listener.reply_received.is_set():
                result["reply_received"] = True
                result["failed_stage"] = ack_stage
                if not result["turn_started"]:
                    result.update(turn_started=True, turn_started_s=round(elapsed, 1))
                return result
            pending = env.pending(name)
            if pending is not None and not result["turn_started"]:
                if pending > baseline:
                    seen_queued = True
                elif seen_queued:
                    result.update(turn_started=True, turn_started_s=round(elapsed, 1))
            if elapsed >= reply_timeout:
                break
            sleep(POLL_S)
        result["failed_stage"] = ack_stage or ("reply_received" if result["turn_started"] else "turn_started")
        return result
    finally:
        listener.close()


def main(argv=None, env=None, sleep=time.sleep, clock=time.monotonic) -> int:
    parser = argparse.ArgumentParser(prog="unimatrix-codex-reply-roundtrip", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print the JSON result only")
    parser.add_argument("--peer", help="probe this Codex peer instead of the first ready one")
    parser.add_argument("--timeout", "--reply-timeout", dest="reply_timeout", type=float,
                        default=DEFAULT_REPLY_TIMEOUT, help="bound on the wait for the reply, seconds")
    parser.add_argument("--close-timeout", type=float, default=CLIENT_CLOSE_TIMEOUT_S,
                        help="bound on the wait for the endpoint to close the send connection, seconds")
    parser.add_argument("--endpoint-dir", default=None)
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        if env is None:
            env = RouterEnv(_load_router(), args.endpoint_dir)
            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        result = run_probe(env, args.peer, args.reply_timeout, sleep, clock, args.close_timeout)
    except Refusal as exc:
        print(json.dumps({"refused": exc.reason, "detail": exc.detail,
                          "endpoint_listening": False, "written": False, "server_closed": False,
                          "turn_started": False,
                          "turn_started_s": None, "reply_received": False}))
        print(f"unimatrix-codex-reply-roundtrip: refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    if not args.json:
        print(f"unimatrix-codex-reply-roundtrip: peer={result['peer']} written={result['written']} "
              f"server_closed={result['server_closed']} turn_started={result['turn_started']} "
              f"reply_received={result['reply_received']}", file=sys.stderr)
    return 0 if result["reply_received"] and result["server_closed"] else 1


if __name__ == "__main__":
    sys.exit(main())
