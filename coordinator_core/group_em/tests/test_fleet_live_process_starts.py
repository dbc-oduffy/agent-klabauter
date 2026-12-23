"""Process starts made by one fleet refresh over the real transport and the real autolink module.

The signed membership is faked, so the starts its signature check makes are not counted."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.group_em import box_transport, fleet_live, member_box

MEMBERS = [
    {"box": name, "host": f"{name}.local", "user": "pm"} for name in ("alpha", "bravo", "charlie")
]
BOXES = [{"box_id": m["box"], "alias": m["box"], "roster_only": True} for m in MEMBERS]


class _Mem:
    class MembershipError(Exception):
        pass

    def verified_members(self, home, run=None):
        return list(MEMBERS)


PROCESS_LOAD_STOP_FOR = {"polling-watches-and-waiters": "test_a_dial_put_back_turns_the_window_check_red"}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Faked process layer; ``starts`` records every argv, ``answering`` names the boxes that reply."""
    starts: list = []
    answering: set = set()

    def run(argv, *a, **k):
        starts.append([str(x) for x in argv])
        host = str(argv[-2])
        name = host.rpartition("@")[2].split(".")[0]
        if name in answering:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"box": name, "cpu_cores": 8}), "")
        return subprocess.CompletedProcess(argv, 255, "", "connect to host: no route")

    def no_popen(*a, **k):
        raise AssertionError(f"unfaked process start: {a}")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", no_popen)
    monkeypatch.setattr(box_transport.shutil, "which", lambda name: name)
    monkeypatch.setattr(box_transport, "_admit", lambda *a: ("nonce", None))
    monkeypatch.setattr(box_transport, "_unlock", lambda *a: None)
    monkeypatch.setattr(member_box, "_membership", lambda: _Mem())
    monkeypatch.setattr(member_box, "_registry_name_sets", lambda home: [])
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **k: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def gather(now: float, **kw):
        return fleet_live.gather(
            list(BOXES), local_sample=lambda: {}, local_id="here", now=now,
            cache_path=tmp_path / "cache.json", snapshot_path=tmp_path / "snapshot.json", **kw)

    return gather, starts, answering


def _dialled(starts: list) -> list:
    return sorted(argv[-2].rpartition("@")[2].split(".")[0] for argv in starts)


def _assert_only_relay_dials(starts: list) -> None:
    for argv in starts:
        assert argv[0] == "ssh" and argv[-1] == "specs" and "-G" not in argv, argv
        assert not any("machine-local" in x or "_machine_local" in x for x in argv), argv


def test_one_refresh_dials_each_box_once_and_reads_the_registry_in_process(fleet) -> None:
    gather, starts, answering = fleet
    answering.update(m["box"] for m in MEMBERS)
    rows = gather(1000.0, refresh=True)
    _assert_only_relay_dials(starts)
    assert _dialled(starts) == ["alpha", "bravo", "charlie"]
    assert {r["state"] for r in rows} == {"ok"}


def test_a_second_refresh_inside_the_window_starts_nothing_and_keeps_the_rows(fleet, tmp_path: Path) -> None:
    gather, starts, answering = fleet
    answering.update(m["box"] for m in MEMBERS)
    first = gather(1000.0, refresh=True)
    starts.clear()
    second = gather(1000.0 + fleet_live.REFRESH_REUSE_S - 1, refresh=True)
    assert starts == []
    far = lambda rows: [(r["box"], r["state"], r["sampled_at"]) for r in rows if r["box"] != "here"]  # noqa: E731
    assert far(second) == far(first)
    snapshot = json.loads((tmp_path / "snapshot.json").read_text("utf-8"))["boxes"]
    assert snapshot["alpha"]["observed_at"] == 1000.0

    gather(1000.0 + fleet_live.REFRESH_REUSE_S + 1, refresh=True)
    assert _dialled(starts) == ["alpha", "bravo", "charlie"]


PROCESS_LOAD_STOP_FOR = {
    "polling-watches-and-waiters": "test_a_dial_put_back_turns_the_window_check_red",
}


def test_a_dial_put_back_turns_the_window_check_red(fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_live, "REFRESH_REUSE_S", 0.0)
    with pytest.raises(AssertionError):
        test_a_second_refresh_inside_the_window_starts_nothing_and_keeps_the_rows(fleet, tmp_path)
    assert fleet[1], "the check failed without a repeated dial"


def test_a_box_that_does_not_answer_waits_and_the_wait_grows(fleet) -> None:
    gather, starts, answering = fleet
    answering.update(("alpha", "bravo"))
    base = fleet_live.BACKOFF_BASE_S
    gather(1000.0, refresh=True)
    now, waits = 1000.0, []
    for _ in range(3):
        starts.clear()
        step = 1.0
        while "charlie" not in _dialled(starts):
            gather(now + step * base - 1, refresh=True)
            assert "charlie" not in _dialled(starts)
            rows = gather(now + step * base, refresh=True)
            step += 1
        _assert_only_relay_dials(starts)
        waits.append(step - 1)
        now += (step - 1) * base
        assert [r["state"] for r in rows if r["box"] == "charlie"] == ["unreachable"]
    assert waits == [1, 2, 4]


def test_a_gather_that_is_not_a_refresh_dials_every_time(fleet) -> None:
    gather, starts, answering = fleet
    answering.update(m["box"] for m in MEMBERS)
    gather(1000.0)
    gather(1001.0)
    _assert_only_relay_dials(starts)
    assert len(starts) == 6


def test_the_config_identity_file_is_read_without_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "relay_key").write_text("k", encoding="utf-8")
    (ssh / "config").write_text(
        "Host alpha*\n  IdentityFile ~/.ssh/relay_key\nHost *\n  IdentityFile ~/.ssh/id_rsa\n", encoding="utf-8")
    al = member_box._autolink()
    assert Path(member_box._config_identity_file(al, "pm@alpha.local")) == ssh / "relay_key"
    assert member_box._config_identity_file(al, "pm@bravo.local") is None


def _fake_legs(monkeypatch: pytest.MonkeyPatch, registry: dict, member: dict) -> None:
    monkeypatch.setattr(fleet_live, "_registry_row", lambda *a: dict(registry))
    monkeypatch.setattr(fleet_live, "_member_row", lambda *a: dict(member))


def test_a_down_box_with_no_member_route_still_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    down = {"_fail": fleet_live.STATE_UNREACHABLE, "reason": "ssh_exit_255", "_res": {"reason": "ssh_exit_255"}}
    _fake_legs(monkeypatch, down, {"_fail": fleet_live.STATE_ERROR, "reason": "no_member_route:not_a_member"})
    memory: dict = {}
    waits = []
    for now in range(6):
        fleet_live._remember_dial(memory, fleet_live._refresh_far_row({"box_id": "delta"}, 1.0, memory), float(now))
        waits.append(memory["wait"])
    base = fleet_live.BACKOFF_BASE_S
    assert waits == [base, base, base, 2 * base, base, 4 * base]


def test_a_box_that_answered_its_registry_route_is_not_then_reported_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = {"_fail": fleet_live.STATE_ERROR, "reason": "ssh_exit_1", "_res": {"reason": "ssh_exit_1"}}
    _fake_legs(monkeypatch, refused, {"_fail": fleet_live.STATE_UNREACHABLE, "reason": "ssh_exit_255"})
    memory: dict = {}
    fleet_live._refresh_far_row({"box_id": "delta"}, 1.0, memory)
    second = fleet_live._refresh_far_row({"box_id": "delta"}, 1.0, memory)
    assert second["_fail"] == fleet_live.STATE_ERROR
    assert second["reason"] == "ssh_exit_1; unimatrix ssh_exit_255"
    assert "leg" not in memory


@pytest.mark.parametrize("config", [
    "Host *\n  IdentityFile ~/.ssh/%r_key\n",
    "Host *\n  IdentityFile ~/.ssh/%u_key\n",
    "Host *\n  IdentityFile ${KEYDIR}/key\n",
    "Match exec true\n  IdentityFile ~/.ssh/key\n",
])
def test_ssh_answers_what_the_config_read_cannot(config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "config").write_text(config, encoding="utf-8")
    monkeypatch.setattr(member_box, "_system_ssh_config", lambda: tmp_path / "absent")
    al = member_box._autolink()
    assert member_box._config_identity_file(al, "pm@alpha.local", ask=lambda: "from-ssh") == "from-ssh"


def test_one_refresh_reaches_a_box_through_its_tunnel_and_then_dials_it_first(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts: list = []

    def once(_box, argv, *_a):
        hosts.append(argv[-2])
        return {"ok": False, "reason": "ssh_exit_255"} if argv[-2] == "lan" else {"ok": True}

    monkeypatch.setattr(box_transport, "_invoke_once", once)
    monkeypatch.setattr(box_transport, "ssh_host", lambda _box: "lan")
    monkeypatch.setattr(box_transport, "_registered", lambda *a: None)
    monkeypatch.setattr(box_transport, "_op_allowed", lambda _op: True)
    monkeypatch.setattr(box_transport, "_remote_command", lambda *a, **k: "cmd")
    monkeypatch.setattr(box_transport.box_registry, "transport_problem", lambda _t: None)
    box = {"box_id": "far", "transport": {"invoke": "/x/coordinator-invoke", "tunnel_host": "tunnel"}}
    memory: dict = {}
    for _ in range(2):
        assert box_transport.invoke_remote(box, "op", {}, lambda *a: None, timeout=5.0, memory=memory)["ok"]
    assert hosts == ["lan", "tunnel", "tunnel"]
