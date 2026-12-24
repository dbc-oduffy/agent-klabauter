"""unimatrix-send.py types a listed off-box route it cannot reach: STATE `unreachable` and a typed send miss naming a relay route."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("unimatrix_send_unreachable", Path(__file__).resolve().parents[1] / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

FAR = "claude-unreal-holode-codex-gipsy-4.gipsy"
FAR_PRINTED = "claude-unreal-holode-codex-gipsy-4-gipsy"  # --list prints a Claude row as <repo>-<id>-<box slug>
MISS = {"ok": False, "miss": True, "error": f"no session is registered under the name {FAR}", "peers": []}


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, listing, send_reply=None) -> None:
        self.listing, self.send_reply, self.reqs = listing, send_reply, []

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, timeout=None):
        self.reqs.append(req)
        return self.listing if req.get("op") == "list" else self.send_reply


def _listing(*agents, peers=()):
    return {"ok": True, "peers": list(peers), "reachable": [a["name"] for a in agents], "agents": list(agents)}


FAR_ROW = {"name": FAR, "box": "gipsy", "vendor": "claude", "this_box": False}
LOCAL_ROW = {"name": "mac-claude", "box": "mac", "vendor": "claude", "this_box": True}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID", raising=False)
    monkeypatch.setattr(us, "_session_entries", lambda: [])
    real = us._sibling
    contract = real("unimatrix-peer-contract.py", "unimatrix_peer_contract_unreach")
    monkeypatch.setattr(contract, "local_box", lambda: "mac")
    monkeypatch.setattr(us, "_sibling", lambda f, m: contract if f == "unimatrix-peer-contract.py" else real(f, m))
    monkeypatch.setattr(us, "own_target", lambda: "me")
    monkeypatch.setattr(us, "own_session_name", lambda: "me")


def _gem(monkeypatch, state, cands):
    monkeypatch.setattr(us._core_module("gem_holder"), "resolve", lambda rows, **kw: {"state": state, "candidates": cands})


def _send(monkeypatch, router):
    monkeypatch.setattr(us, "_router", lambda: router)
    return us.main(["--to", FAR, "hi"])


def _list_rows(monkeypatch, capsys, *agents):
    monkeypatch.setattr(us, "_router", lambda: _Router(_listing(*agents)))
    assert us.main(["--list"]) == 0
    return {ln.split("\t")[0]: ln.split("\t") for ln in capsys.readouterr().out.split("\n") if "\t" in ln}


def test_list_keeps_an_unprobed_unregistered_off_box_row_session(monkeypatch, capsys):
    rows = _list_rows(monkeypatch, capsys, FAR_ROW, LOCAL_ROW)
    assert rows[FAR_PRINTED][4] == "session"
    assert rows["mac-claude-mac"][4] != "unreachable"


def test_list_marks_an_off_box_row_unreachable_after_its_own_send_missed(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    capsys.readouterr()
    rows = _list_rows(monkeypatch, capsys, FAR_ROW, LOCAL_ROW)
    assert rows[FAR_PRINTED][4] == "unreachable"
    assert rows["mac-claude-mac"][4] != "unreachable"


def test_a_send_miss_marks_only_that_exact_name_unreachable(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    capsys.readouterr()
    other = {**FAR_ROW, "name": "claude-other.gipsy"}
    rows = _list_rows(monkeypatch, capsys, FAR_ROW, other)
    assert rows[FAR_PRINTED][4] == "unreachable" and rows["claude-other-gipsy"][4] == "session"


def test_a_send_miss_older_than_the_recency_window_no_longer_marks_unreachable(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    capsys.readouterr()
    real = us.time.time
    monkeypatch.setattr(us.time, "time", lambda: real() + 365 * 86400)
    assert _list_rows(monkeypatch, capsys, FAR_ROW)[FAR_PRINTED][4] == "session"


def test_a_later_accepted_send_clears_the_miss_so_the_row_is_session_again(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    assert _list_rows(monkeypatch, capsys, FAR_ROW)[FAR_PRINTED][4] == "unreachable"
    ok = {"ok": True, "queued": True, "msg_id": "m1"}
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), ok)) == 0
    capsys.readouterr()
    assert _list_rows(monkeypatch, capsys, FAR_ROW)[FAR_PRINTED][4] == "session"


def test_list_keeps_a_registered_off_box_peer_ready(monkeypatch, capsys):
    row = {**FAR_ROW, "vendor": "codex"}
    monkeypatch.setattr(us, "_router", lambda: _Router(_listing(row, peers=[FAR])))
    assert us.main(["--list"]) == 0
    rows = {ln.split("\t")[0]: ln.split("\t") for ln in capsys.readouterr().out.split("\n") if "\t" in ln}
    assert rows[FAR][4] == "ready"


def test_off_box_miss_is_typed_and_names_the_single_live_gem(monkeypatch, capsys):
    _gem(monkeypatch, "live", [{"name": "group-em-1", "box": "mac", "address": "group-em-1.mac", "evidence": "record"}])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    first = capsys.readouterr().err.splitlines()[0]
    assert first.startswith(f"unreachable: {FAR}:")
    assert "relay route: unimatrix-send.py --to group-em-1.mac" in first


def test_off_box_miss_names_gem_flag_when_no_single_live_holder(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    first = capsys.readouterr().err.splitlines()[0]
    assert first.startswith(f"unreachable: {FAR}:")
    assert "relay route: unimatrix-send.py --gem" in first


def test_on_box_miss_keeps_the_undelivered_text(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    miss = {**MISS, "error": "no session is registered under the name mac-claude"}
    monkeypatch.setattr(us, "_router", lambda: _Router(_listing(LOCAL_ROW), miss))
    assert us.main(["--to", "mac-claude", "hi"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("undelivered: mac-claude:") and "unreachable:" not in err


def test_miss_on_a_name_the_list_does_not_carry_keeps_the_undelivered_text(monkeypatch, capsys):
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(LOCAL_ROW), MISS)) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"undelivered: {FAR}:") and "unreachable:" not in err


def test_list_keeps_a_far_mistral_row_session_not_unreachable(monkeypatch, capsys):
    row = {**FAR_ROW, "vendor": "mistral"}
    monkeypatch.setattr(us, "_router", lambda: _Router(_listing(row)))
    assert us.main(["--list"]) == 0
    rows = {ln.split("\t")[0]: ln.split("\t") for ln in capsys.readouterr().out.split("\n") if "\t" in ln}
    assert rows[FAR][4] == "session"


def test_list_keeps_stale_and_mirror_only_far_rows_off_unreachable(monkeypatch, capsys):
    stale = {**FAR_ROW, "name": "far-stale", "stale": True}
    mirror = {**FAR_ROW, "name": "far-mirror", "mirror_only": True}
    monkeypatch.setattr(us, "_router", lambda: _Router(_listing(stale, mirror)))
    assert us.main(["--list"]) == 0
    rows = {ln.split("\t")[0]: ln.split("\t") for ln in capsys.readouterr().out.split("\n") if "\t" in ln}
    assert rows["far-stale-gipsy"][4] == "stale" and rows["far-mirror-gipsy"][4] == "mirror-only"


def test_typed_off_box_miss_emits_no_parent_notice(monkeypatch, capsys):
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "parent-1")
    _gem(monkeypatch, "vacant", [])
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"unreachable: {FAR}:") and "next: coordinator-invoke" not in err


def test_failed_relay_lookup_falls_back_to_the_undelivered_text(monkeypatch, capsys):
    def boom(rows, **kw):
        raise RuntimeError("holder lookup failed")
    monkeypatch.setattr(us._core_module("gem_holder"), "resolve", boom)
    assert _send(monkeypatch, _Router(_listing(FAR_ROW), MISS)) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"undelivered: {FAR}:") and "unreachable:" not in err
