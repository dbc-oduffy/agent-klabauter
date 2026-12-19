"""unimatrix-send.py refuses a box-qualified name whose far roster mirror dropped, instead of listing local agents."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_mirror_dropped", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

FAR = "agent-klabauter-d8.machine-a-lan"
MISS = {"ok": False, "miss": True, "error": f"no session is registered under the name {FAR}", "peers": ["mac-a", "mac-b"]}


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, reply) -> None:
        self.reply = reply

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, *timeout):
        if req.get("op") == "list":
            return {"ok": True, "peers": [], "reachable": [], "agents": []}
        return self.reply


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    real = us._sibling
    contract = real("unimatrix-peer-contract.py", "unimatrix_peer_contract_dropped")
    monkeypatch.setattr(contract, "local_box", lambda: "mac")
    membership = real("unimatrix-membership.py", "unimatrix_membership_dropped")
    monkeypatch.setattr(membership, "verified_members", lambda home, **kw: [{"host": "machine-a.local"}])

    def sibling(f, m):
        return {"unimatrix-peer-contract.py": contract, "unimatrix-membership.py": membership}.get(f) or real(f, m)

    monkeypatch.setattr(us, "_sibling", sibling)
    monkeypatch.setattr(us, "own_target", lambda: "me")
    monkeypatch.setattr(us, "own_session_name", lambda: "me")
    monkeypatch.setattr(us, "_router", lambda: _Router(MISS))


def test_dropped_mirror_refuses_names_doctor_and_prints_no_agents(monkeypatch, capsys):
    assert us.main(["--to", FAR, "hi"]) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"unreachable: {FAR}: no roster mirror for box machine-a ")
    assert "unimatrix-doctor.py" in err
    assert "agents:" not in err


def test_unqualified_miss_keeps_agents_listing(monkeypatch, capsys):
    assert us.main(["--to", "nobody", "hi"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("undelivered: nobody:") and "agents: mac-a, mac-b" in err


def test_local_box_label_keeps_undelivered(monkeypatch, capsys):
    assert us.main(["--to", "nobody.mac", "hi"]) == 1
    assert capsys.readouterr().err.startswith("undelivered: nobody.mac:")


def test_label_not_a_verified_member_keeps_undelivered(monkeypatch, capsys):
    assert us.main(["--to", "nobody.elsewhere", "hi"]) == 1
    assert capsys.readouterr().err.startswith("undelivered: nobody.elsewhere:")
