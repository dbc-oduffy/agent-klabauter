"""A Codex message the router logs SENT-TRANSPORT names its listed address, and a reply to the one-shot transport name reaches the Codex.

Reuses the listed-ready fixture: a daemon-addressed Codex peer (holder dead, address_version bound) sends to a live
Claude session through Router._dispatch(send) -> _transport_send_to_session; the reply goes to the transport name.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_unimatrix_codex_route_listed_ready_send import (  # noqa: E402
    CLAUDE, CODEX, THREAD, Fixture, _assert_delivered, router,  # noqa: F401 - fixture registration
)


def _capture(fx, monkeypatch):
    frames = []

    async def deliver(face, endpoint, frame):
        frames.append((face, endpoint, frame))

    monkeypatch.setattr(fx.router, "_deliver_as_peer", deliver)
    return frames


@pytest.mark.parametrize("bound", [True, False], ids=["as_target", "raw_as"])
def test_transport_frame_names_the_listed_codex_address(tmp_path, monkeypatch, bound):
    fx = Fixture(tmp_path, monkeypatch)
    fx.router.dead_holders.add(CODEX)
    frames = _capture(fx, monkeypatch)
    out = fx.send(CODEX, CLAUDE, **({"as_target": THREAD} if bound else {}))
    _assert_delivered(out)
    content = frames[-1][2]["message"]["content"]
    assert f"[{CODEX} via Unimatrix transport]" in content
    assert f"unimatrix-send --to {CODEX}" in content


def test_a_live_holder_codex_send_carries_no_transport_hint(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    frames = _capture(fx, monkeypatch)
    _assert_delivered(fx.send(CODEX, CLAUDE, as_target=THREAD))
    assert "unimatrix-send --to" not in json.dumps(frames[-1][2])


def test_reply_to_the_transport_name_reaches_the_codex_peer(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    fx.router.dead_holders.add(CODEX)
    out = fx.send(CODEX, CLAUDE, as_target=THREAD)
    _assert_delivered(out)
    reply = fx.send(CLAUDE, out["sender"])
    _assert_delivered(reply)
    assert fx.turns == [CODEX]


def test_a_reply_to_a_transport_with_no_registered_origin_is_refused(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    fx.router.transport_sources["unimatrix-orphan-on-box"] = None
    reply = fx.send(CLAUDE, "unimatrix-orphan-on-box")
    assert reply.get("ok") is False
    assert "has no registered session to reply to" in reply["error"]
    assert fx.turns == []


def test_sent_transport_log_names_the_face_and_endpoint(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    fx.router.dead_holders.add(CODEX)
    logged = []
    monkeypatch.setattr(fx.router, "log", lambda *a: logged.append(a))
    out = fx.send(CODEX, CLAUDE, as_target=THREAD)
    _assert_delivered(out)
    line = next(a for a in logged if a[0] == "SENT-TRANSPORT")
    assert out["sender"] in line and "endpoint" in line
