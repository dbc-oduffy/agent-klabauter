"""`unimatrix-send.py --list` serves the router's published listing, built by the same `listing_rows` the live path prints."""
from __future__ import annotations

import collections
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_send_cached", BIN / "unimatrix-send.py")
us = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(us)

cache = us._core_module("roster_cache")
AGE_LINE = "cached listing, "


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, sub in (("CLAUDE_CONFIG_DIR", "claude"), ("VIBE_HOME", "vibe"), ("COORDINATOR_SETTINGS_HOME", "settings"),
                     ("XDG_DATA_HOME", "xdg")):
        monkeypatch.setenv(key, str(tmp_path / "host" / sub))
    (tmp_path / "host" / "claude" / "sessions").mkdir(parents=True)
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "mac")
    monkeypatch.setattr(us, "_down_bridges", lambda: [])


def _state_dir() -> Path:
    return us._core_module("paths").state_dir() / "router"


def _entry(tmp_path: Path, name: str, file: str = "", **extra) -> None:
    entry = {"name": name, "pid": os.getppid(), "sessionId": f"s-{name}", **extra}
    (tmp_path / "host" / "claude" / "sessions" / f"{file or name}.json").write_text(json.dumps(entry), encoding="utf-8")


def _resp(*agents, peers=()) -> dict:
    return {"ok": True, "peers": list(peers), "reachable": [a["name"] for a in agents], "agents": list(agents)}


def _agent(name: str, vendor: str = "claude", box: str = "mac", this_box: bool = True) -> dict:
    return {"name": name, "vendor": vendor, "box": box, "this_box": this_box}


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait()
    return child.pid


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp: dict) -> None:
        self.resp, self.calls = resp, 0

    def endpoint_path(self, seed, d=None) -> str:
        return "ctl"

    def request_line(self, ctl, req, timeout=None) -> dict:
        self.calls += 1
        return self.resp


def _publish(resp: dict) -> list:
    rows, footer = us.listing_rows(resp)
    cache.write(_state_dir(), rows, footer, time.time(), far_seen_max_age=1200)
    return rows


def _hook_rows(out: str) -> dict:
    lines = out.split("\n")
    assert lines[0].split("\t")[0] == "NAME"
    return {ln.split("\t")[0]: ln.split("\t") for ln in lines[1:] if len(ln.split("\t")) >= 2}


def _no_live_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args) -> None:
        raise AssertionError(f"a cache hit loaded {args}")

    monkeypatch.setattr(us, "_router", refuse)
    monkeypatch.setattr(us, "_sibling", refuse)


def test_a_thirty_row_listing_reads_each_session_file_once_and_loads_each_sibling_once(monkeypatch, tmp_path) -> None:
    names = [f"repo-{i:02d}" for i in range(30)]
    for name in names:
        _entry(tmp_path, name, unimatrixFarSeen=int(time.time() * 1000))
    agents = [_agent(n) if i % 2 else _agent(n, box="gipsy", this_box=False) for i, n in enumerate(names)]
    us._SIBLINGS.clear()
    contract = us._sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    monkeypatch.setattr(contract, "local_box", lambda: "mac")
    roster = us._sibling("unimatrix-roster.py", "unimatrix_roster_send")
    reads, loads = collections.Counter(), collections.Counter()
    real_read, real_spec = roster.read_session_json, importlib.util.spec_from_file_location

    def read(path) -> object:
        reads[str(path)] += 1
        return real_read(path)

    def spec(name, location, *args, **kwargs):
        if name.endswith("_send"):
            loads[name] += 1
        return real_spec(name, location, *args, **kwargs)

    monkeypatch.setattr(roster, "read_session_json", read)
    monkeypatch.setattr(importlib.util, "spec_from_file_location", spec)
    rows, _ = us.listing_rows(_resp(*agents))
    assert len(rows) == 30
    assert len(reads) == 30 and set(reads.values()) == {1}
    assert set(loads.values()) <= {1}


def test_holder_is_the_sessions_own_process_never_the_routers(tmp_path) -> None:
    router = os.getpid()
    _entry(tmp_path, "native", procStart="start")
    _entry(tmp_path, "face", pid=router, unimatrixRouterPid=router, sessionId="peer-face-1", vendor="claude")
    _entry(tmp_path, "codex-a", pid=router, unimatrixRouterPid=router, vendor="codex", codexPid=os.getppid(),
           codexProcStart="cstart")
    _entry(tmp_path, "grok-a", pid=router, unimatrixRouterPid=router, vendor="grok", hostPid=os.getppid(),
           hostProcStart="gstart")
    _entry(tmp_path, "agy-a", vendor="agy")
    rows, _ = us.listing_rows(_resp(_agent("native"), _agent("face"), _agent("codex-a", "codex"),
                                    _agent("grok-a", "grok"), _agent("agy-a", "agy")))
    holders = [row["holder"] for row in rows]
    assert holders == [{"pid": os.getppid(), "procStart": "start"}, None,
                       {"pid": os.getppid(), "procStart": "cstart"}, {"pid": os.getppid(), "procStart": "gstart"}, None]


@pytest.mark.parametrize("command", [["codex", "app-server"], None])
def test_an_app_server_or_unreadable_process_is_never_a_threads_holder(monkeypatch, tmp_path, command) -> None:
    _entry(tmp_path, "codex-a", pid=os.getpid(), unimatrixRouterPid=os.getpid(), vendor="codex",
           codexPid=os.getppid(), codexProcStart="cstart")
    monkeypatch.setattr(us._core_module("proc"), "_process_argv", lambda pid: command)
    rows, _ = us.listing_rows(_resp(_agent("codex-a", "codex")))
    assert rows[0]["holder"] is None


@pytest.mark.parametrize("ms, passes", [(250.0, True), (250.5, False)])
def test_the_latency_probe_fails_a_run_over_the_hooks_limit(monkeypatch, ms, passes) -> None:
    spec = importlib.util.spec_from_file_location("list_latency_probe", BIN / "tests" / "probe_unimatrix_list_latency.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    monkeypatch.setattr(probe, "_spawn", lambda argv: (ms, 0, "NAME\tBOX\nrepo\tmac\n"))
    assert probe.measure(["x"], 1)[1] is passes


def test_a_row_another_box_owns_never_lists_alive_yes_live_or_cached(monkeypatch, tmp_path, capsys) -> None:
    name = "repo-1a2b-on-gipsy"
    _entry(tmp_path, name, vendor="muse")
    probed = []
    monkeypatch.setitem(us._ALIVE_PROBES, "muse", lambda n: probed.append(n) or "yes")
    resp = _resp(_agent(name, "muse"))
    monkeypatch.setattr(us, "_router", lambda: _Router(resp))
    assert us.main(["--list"]) == 0
    live = _hook_rows(capsys.readouterr().out)
    _publish(resp)
    assert us.main(["--list"]) == 0
    cached = _hook_rows(capsys.readouterr().out)
    assert [r[5] for r in (*live.values(), *cached.values())] == ["unknown", "unknown"]
    assert probed == []


def test_a_far_sighting_lists_as_seen(tmp_path, capsys) -> None:
    _entry(tmp_path, "far-1", unimatrixRemote="u@gipsy", unimatrixFarSeen=int(time.time() * 1000) - 5000)
    _publish(_resp(_agent("far-1", box="gipsy", this_box=False)))
    assert us.main(["--list"]) == 0
    row = next(iter(_hook_rows(capsys.readouterr().out).values()))
    assert row[2] == "no" and row[5].startswith("seen ")


def test_a_hit_prints_the_published_listing_and_its_age_without_the_live_modules(monkeypatch, tmp_path, capsys) -> None:
    _entry(tmp_path, "native")
    _publish(_resp(_agent("native"), peers=["native"]))
    _no_live_modules(monkeypatch)
    assert us.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert _hook_rows(out)["native-mac"][4] == "ready"
    assert us.LEGEND in out
    assert out.rstrip("\n").split("\n")[-1].startswith(AGE_LINE)


def test_a_session_that_ended_after_publication_is_absent(tmp_path, capsys) -> None:
    _entry(tmp_path, "native")
    _entry(tmp_path, "gone")
    rows = _publish(_resp(_agent("native"), _agent("gone")))
    rows[1]["holder"] = {"pid": _dead_pid(), "procStart": "x"}
    cache.write(_state_dir(), rows, [], time.time(), far_seen_max_age=1200)
    assert us.main(["--list"]) == 0
    assert list(_hook_rows(capsys.readouterr().out)) == ["native-mac"]


@pytest.mark.parametrize("argv", [["--list", "--roles"], ["--list", "--endpoint-dir", "d"], ["--list"]])
def test_the_live_path_has_no_age_line(monkeypatch, tmp_path, capsys, argv) -> None:
    _entry(tmp_path, "native")
    resp = _resp(_agent("native"))
    if argv != ["--list"]:
        _publish(resp)
    router = _Router(resp)
    monkeypatch.setattr(us, "_router", lambda: router)
    assert us.main(argv) == 0
    assert router.calls == 1
    assert AGE_LINE not in capsys.readouterr().out
