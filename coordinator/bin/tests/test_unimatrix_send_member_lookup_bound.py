"""unimatrix-send: naming the boxes behind a listing's IPs never waits on a powered-off box."""
import importlib.util
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parent.parent
DEAD = "dead.local"


@pytest.fixture
def us(monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_send_lookup_bound", BIN / "unimatrix-send.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    release = threading.Event()
    asked = []

    def getaddrinfo(host, *_args, **_kwargs):
        asked.append(host)
        if host == DEAD:
            release.wait(30)
            raise socket.gaierror("no answer")
        return [(None, None, None, "", ("192.168.1.20", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    siblings = {
        "unimatrix-roster.py": SimpleNamespace(settings_home=lambda: None),
        "unimatrix-membership.py": SimpleNamespace(
            verified_members=lambda _home: [{"host": DEAD}, {"host": "live.local"}]),
    }
    monkeypatch.setattr(mod, "_sibling", lambda name, _alias: siblings[name])
    monkeypatch.setattr(mod, "_IP_HOSTS_WAIT_SECONDS", 0.3)
    mod.asked = asked
    yield mod
    release.set()


@pytest.mark.deliberate_wall_clock(reason="one box never answers; it may cost one wait")
def test_a_dead_box_costs_one_bounded_wait_and_the_live_box_is_still_named(us):
    started = time.monotonic()
    for _row in range(20):
        assert us._member_ip_hosts() == {"192.168.1.20": "live.local"}
    assert time.monotonic() - started < 3
    assert sorted(us.asked) == [DEAD, "live.local"]


def test_the_held_answer_expires(us, monkeypatch):
    us._member_ip_hosts()
    monkeypatch.setattr(us, "_IP_HOSTS_TTL_SECONDS", 0.0)
    us._member_ip_hosts()
    assert us.asked.count("live.local") == 2


def test_unusable_membership_is_not_held(us, monkeypatch):
    good = us._sibling

    def broken(_name, _alias):
        raise RuntimeError("membership unreadable")

    monkeypatch.setattr(us, "_sibling", broken)
    assert us._member_ip_hosts() == {}
    monkeypatch.setattr(us, "_sibling", good)
    assert us._member_ip_hosts() == {"192.168.1.20": "live.local"}
