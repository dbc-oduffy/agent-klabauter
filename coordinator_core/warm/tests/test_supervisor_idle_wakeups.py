"""The supervisor's accept loop blocks while idle and every stop path still wakes it at once."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from coordinator_core.warm import supervisor


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass


def _start(poll: float):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Quiet)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=poll), daemon=True)
    thread.start()
    time.sleep(0.1)
    return httpd, thread


def test_idle_accept_poll_is_far_longer_than_the_old_half_second():
    assert supervisor._ACCEPT_POLL_SECS >= 60.0


@pytest.mark.deliberate_wall_clock(reason="the loop is blocked in accept; closing must wake it")
def test_close_listener_wakes_a_blocked_accept_loop_quickly():
    httpd, thread = _start(supervisor._ACCEPT_POLL_SECS)
    t0 = time.monotonic()
    supervisor._shutdown_accept_loop(httpd)
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - t0
    httpd.server_close()
    assert not thread.is_alive()
    assert elapsed < 1.0


@pytest.mark.deliberate_wall_clock(reason="the loop is blocked; stopping must wake it")
def test_stop_path_through_the_context_wakes_the_loop():
    httpd, thread = _start(supervisor._ACCEPT_POLL_SECS)
    ctx = supervisor._ServerContext.__new__(supervisor._ServerContext)
    ctx.httpd = httpd
    t0 = time.monotonic()
    ctx.close_listener()
    thread.join(timeout=2.0)
    httpd.server_close()
    assert not thread.is_alive()
    assert time.monotonic() - t0 < 1.0


def test_loop_that_never_started_returns_at_the_cap_and_never_raises():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Quiet)
    t0 = time.monotonic()
    supervisor._shutdown_accept_loop(httpd, cap_secs=0.3)
    httpd.server_close()
    assert 0.25 <= time.monotonic() - t0 < 2.0


def test_wake_connections_are_served_harmlessly_and_the_loop_exits_once():
    httpd, thread = _start(supervisor._ACCEPT_POLL_SECS)
    supervisor._shutdown_accept_loop(httpd)
    supervisor._shutdown_accept_loop(httpd, cap_secs=0.3)
    thread.join(timeout=2.0)
    httpd.server_close()
    assert not thread.is_alive()
