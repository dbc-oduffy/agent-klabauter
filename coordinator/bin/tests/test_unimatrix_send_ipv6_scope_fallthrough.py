"""A far-box name whose first getaddrinfo row is a malformed link-local IPv6 sockaddr still connects over the reachable IPv4 row."""
import importlib.util
import socket
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
BAD_V6_ROW = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1005:278c:6ebe:92ac", 22, 0x7FFFFFFF, 4))


def load(name):
    spec = importlib.util.spec_from_file_location(f"unimatrix_{name}_scope", BIN / f"unimatrix-{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def listener():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        yield srv.getsockname()[1]


def resolver(port):
    rows = [BAD_V6_ROW, (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    return lambda host, p, *a, **k: list(rows)


def test_lan_reachable_dials_the_ipv4_row_when_the_ipv6_row_is_malformed(listener, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(socket, "getaddrinfo", resolver(listener))
    assert roster.lan_reachable("farbox", resolve=lambda alias: ("farbox.local", listener)) is True


def test_tcp_connect_skips_the_malformed_row(listener, monkeypatch: pytest.MonkeyPatch) -> None:
    far = load("roster")._box_mux()._far_addresses()
    monkeypatch.setattr(socket, "getaddrinfo", resolver(listener))
    assert far.tcp_connect("farbox.local", listener) is True


def test_every_row_failing_is_an_oserror_never_an_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    far = load("roster")._box_mux()._far_addresses()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, p, *a, **k: [BAD_V6_ROW])
    with pytest.raises(OSError):
        far.dial(("farbox.local", 22), 0.2)
    assert far.tcp_connect("farbox.local", 22, 0.2) is False
