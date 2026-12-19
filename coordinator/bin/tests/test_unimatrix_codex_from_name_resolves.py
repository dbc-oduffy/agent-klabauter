"""A Codex face is reachable by the exact from-name it sends under: `<face>.<local box label>` resolves to the face.

Default path: Router.pick_peer and Router._dispatch_once (op send) over a router holding one Codex peer; the local box
is pinned through the contract. Strict: a far-box suffix, an unknown stem and a sibling face never map to the peer.
"""
import asyncio
import importlib.util
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pr = _load("unimatrix-peer-router.py", "codex_from_name_router")

FACE = "claude-unreal-holode-codex-machine-a-57"
SIBLING = "claude-unreal-holode-codex-machine-a-238"
FROM_NAME = f"{FACE}.Machine-a"


class _LiveFace:
    def poll(self):
        return None


@pytest.fixture
def router(tmp_path, monkeypatch):
    monkeypatch.setattr(pr._contract(), "local_box", lambda: "machine-a")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    r = pr.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps", adapters={})
    r.peers[FACE] = {"name": FACE, "vendor": "codex", "target": "t57"}
    r.faces[FACE] = _LiveFace()
    r.peer_stale = lambda name: False
    return r


def test_exact_from_name_picks_the_face(router):
    assert router.pick_peer(FACE) == FACE
    assert router.pick_peer(FROM_NAME) == FACE
    assert router.pick_peer(f"{FACE}.machine-a") == FACE


def test_far_suffix_unknown_stem_and_sibling_never_pick_the_face(router):
    assert router.pick_peer(f"{FACE}.gipsy") is None
    assert router.pick_peer(f"unknown-stem.Machine-a") is None
    assert router.pick_peer(f"{SIBLING}.Machine-a") is None


def test_send_to_the_exact_from_name_reaches_the_face(router, monkeypatch):
    turned = []

    async def turn(peer, wrapped, **kw):
        turned.append(peer)
        return {"queued": True, "msg_id": "m57"}

    monkeypatch.setattr(router, "turn", turn)
    out = asyncio.run(router._dispatch_once({"op": "send", "to": FROM_NAME, "as": "cli", "text": "reply to 57"}))
    assert out.get("ok") is True and out.get("msg_id") == "m57", out
    assert turned == [FACE]


def test_send_to_a_far_suffixed_or_sibling_name_is_refused(router, monkeypatch):
    async def turn(peer, wrapped, **kw):
        raise AssertionError("no delivery expected")

    monkeypatch.setattr(router, "turn", turn)
    for to in (f"{FACE}.gipsy", f"{SIBLING}.Machine-a"):
        out = asyncio.run(router._dispatch_once({"op": "send", "to": to, "as": "cli", "text": "reply to 57"}))
        assert out.get("ok") is False, (to, out)
