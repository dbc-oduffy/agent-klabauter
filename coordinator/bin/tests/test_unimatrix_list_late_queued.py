"""--list STATE and PENDING count a Codex peer's late-queued ids, the same backlog the send path reports."""
import importlib.util
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


send = _load("unimatrix-send.py", "unimatrix_send_list_late")
LATE = "queued-late-after-timeout"
IDS = [f"id{i:02d}" for i in range(10)]


def _entry(**extra):
    return {"pending": 2, "oldest_age_s": 88.0, "failed": [],
            "outcomes": {i: LATE for i in IDS},
            "late_age_s": {i: 1187.0 + 100 * n for n, i in enumerate(IDS)}, **extra}


def test_pending_cell_counts_late_ids_and_takes_the_oldest_over_all():
    assert send._pending_cell(_entry()) == f"12, oldest {send._age(2087.0)}"


def test_late_ids_without_router_age_fall_back_to_latency():
    e = {"pending": 0, "oldest_age_s": 0.0, "outcomes": {"a": LATE}, "late_latency_s": {"a": 300.0}}
    assert send._pending_cell(e) == f"1, oldest {send._age(300.0)}"


def test_peer_with_late_ids_is_not_ready_even_without_a_passed_deliver_by():
    cell = send._held_overdue_cell(_entry(deliver_by=time.time() + 600))
    assert cell == f"mid-turn/held, oldest {send._age(2087.0)}"


def test_late_ids_alone_make_the_peer_not_ready():
    e = {"pending": 0, "oldest_age_s": 0.0, "outcomes": {"a": LATE}, "late_age_s": {"a": 50.0}}
    assert send._held_overdue_cell(e).startswith("mid-turn/held")


def test_clean_peer_stays_ready_and_overdue_pending_still_holds():
    assert send._held_overdue_cell({"pending": 2, "oldest_age_s": 5.0, "deliver_by": time.time() + 60}) == ""
    assert send._held_overdue_cell({"pending": 0, "oldest_age_s": 0.0, "outcomes": {"x": "delivered-hook"}}) == ""
    assert send._pending_cell({"pending": 0, "outcomes": {"x": "delivered-hook"}}) == "0"
    assert send._held_overdue_cell({"pending": 2, "oldest_age_s": 90.0, "deliver_by": time.time() - 1}).startswith("mid-turn")


def test_list_agents_row_shows_not_ready_with_true_count(monkeypatch, capsys):
    pend = {"codex-a": _entry()}
    roster = {"reachable": ["codex-a"], "agents": {"codex-a": {"vendor": "codex", "box": "b", "this_box": True}},
              "owners": {"codex-a": "b"}, "local": "b", "entries": lambda: [], "router_lists_agents": True,
              "shown": {"codex-a": "codex-a"}, "peers": {"codex-a"}, "pend": pend}

    class R:
        def request_line(self, ctl, req):
            return {"ok": True, "reachable": ["codex-a"]}

    monkeypatch.setattr(send, "_resolve_roster", lambda resp: roster)
    monkeypatch.setattr(send, "_grok_queued_only", lambda *a: False)
    monkeypatch.setattr(send, "_listed_unreachable", lambda *a: False)
    monkeypatch.setattr(send, "_alive_cell", lambda row: "yes")
    monkeypatch.setattr(send, "_print_down_bridges", lambda: None)
    assert send._list_agents(R(), "ctl") == 0
    out = capsys.readouterr().out
    row = next(l for l in out.splitlines() if l.startswith("codex-a"))
    assert "mid-turn/held" in row and "\tready\t" not in row
    assert f"12, oldest {send._age(2087.0)}" in row
