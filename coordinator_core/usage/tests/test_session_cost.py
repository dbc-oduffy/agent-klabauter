"""session_cost: incremental offset + running-sum cache, parity with agent_usage._messages."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.usage import agent_usage, price_table, session_cost
from coordinator_core.usage.price_table import estimate_usd

OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"


def row(mid, rid, out=1000, model=OPUS, inp=100):
    msg = {"model": model, "usage": {"input_tokens": inp, "output_tokens": out,
                                     "cache_read_input_tokens": 50, "cache_creation_input_tokens": 10}}
    if mid is not None:
        msg["id"] = mid
    ev = {"type": "assistant", "message": msg}
    if rid is not None:
        ev["requestId"] = rid
    return json.dumps(ev) + "\n"


def usd_of(model=OPUS, out=1000, inp=100):
    u = {"input_tokens": inp, "output_tokens": out,
         "cache_read_input_tokens": 50, "cache_creation_input_tokens": 10}
    return estimate_usd(model, u)


def write(path: Path, *rows: str, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8", newline="") as h:
        h.write("".join(rows))


def append(path: Path, *rows: str):
    write(path, *rows, mode="a")


@pytest.fixture
def sess(tmp_path):
    main = tmp_path / "proj" / "abc.jsonl"
    return main, tmp_path / "cache" / "abc.json"


def adv(sess, now=1000.0, budget=10**9):
    main, cache = sess
    return session_cost.advance(str(main), cache, now=now, byte_budget=budget)


def cache_of(sess):
    return json.loads(sess[1].read_text(encoding="utf-8"))


def test_parity_with_messages_and_all_three_file_kinds(sess):
    main, _ = sess
    sub = main.with_suffix("") / "subagents"
    write(main, row("m1", "r1"), row("m1", "r1", out=5000), row("m2", "r2", model=HAIKU), "not json\n")
    write(sub / "agent-a.jsonl", row("s1", "q1"), row(None, None), row(None, None))
    write(sub / "workflows" / "wf_x" / "agent-b.jsonl", row("w1", "z1"))
    write(sub / "workflows" / "wf_x" / "journal.jsonl", row("j1", "y1"))
    files = [main, sub / "agent-a.jsonl", sub / "workflows" / "wf_x" / "agent-b.jsonl"]
    expected = sum(estimate_usd(m["model"], m["usage"]) for f in files
                   for m in agent_usage._messages(str(f)))
    got = adv(sess)
    assert got["usd"] == pytest.approx(expected)
    assert got["complete"] is True
    assert got["files"] == 3
    assert session_cost.render(got) == f"~${expected:.2f}"


def test_incremental_reads_only_appended_range(sess):
    main, _ = sess
    write(main, row("m1", "r1"))
    adv(sess, now=1000.0)
    off1 = cache_of(sess)["files"]["abc.jsonl"]["offset"]
    assert off1 == main.stat().st_size
    append(main, row("m2", "r2"))
    got = adv(sess, now=1100.0)
    c = cache_of(sess)["files"]["abc.jsonl"]
    assert c["offset"] == main.stat().st_size > off1
    assert got["usd"] == pytest.approx(2 * usd_of())


def test_duplicate_after_append_boundary_replaces(sess):
    main, _ = sess
    write(main, row("m1", "r1", out=1000))
    adv(sess, now=1000.0)
    append(main, row("m1", "r1", out=3000))
    got = adv(sess, now=1100.0)
    assert got["usd"] == pytest.approx(usd_of(out=3000))


def test_torn_trailing_line_counts_once_when_completed(sess):
    main, _ = sess
    full = row("m2", "r2")
    write(main, row("m1", "r1"), full[:20])
    got = adv(sess, now=1000.0)
    assert got["usd"] == pytest.approx(usd_of())
    assert cache_of(sess)["files"]["abc.jsonl"]["offset"] == len(row("m1", "r1").encode())
    append(main, full[20:])
    got = adv(sess, now=1100.0)
    assert got["usd"] == pytest.approx(2 * usd_of())
    assert adv(sess, now=1200.0)["usd"] == pytest.approx(2 * usd_of())


def test_truncation_resets_and_reparses(sess):
    main, _ = sess
    write(main, row("m1", "r1"), row("m2", "r2"))
    adv(sess, now=1000.0)
    write(main, row("m3", "r3", out=2000))
    got = adv(sess, now=1100.0)
    assert got["usd"] == pytest.approx(usd_of(out=2000))


def test_byte_budget_backlog_converges(sess):
    main, _ = sess
    rows = [row(f"m{i}", f"r{i}") for i in range(6)]
    write(main, *rows)
    one = len(rows[0].encode())
    first = adv(sess, now=1000.0, budget=one * 2)
    assert first["complete"] is False
    assert "+" not in session_cost.render(first)
    got = first
    for _ in range(10):
        got = adv(sess, now=1000.0, budget=one * 2)
        if got["complete"]:
            break
    assert got["complete"] is True
    assert got["usd"] == pytest.approx(6 * usd_of())


def test_throttle_unchanged_transcript_touches_no_directory_or_transcript(sess, monkeypatch):
    main, cache = sess
    write(main, row("m1", "r1"))
    adv(sess, now=1000.0)
    real_open = open

    def guarded_open(path, *a, **k):
        if Path(path) != cache:
            raise AssertionError(f"opened {path}")
        return real_open(path, *a, **k)

    def no_scandir(*a, **k):
        raise AssertionError("scandir")

    monkeypatch.setattr(os, "scandir", no_scandir)
    monkeypatch.setattr("builtins.open", guarded_open)
    got = adv(sess, now=1000.0 + session_cost._RESCAN_AFTER_SEC - 1)
    monkeypatch.undo()
    assert got["usd"] == pytest.approx(usd_of())
    assert cache_of(sess)["main_size"] == main.stat().st_size


def test_appended_turn_folds_inside_rescan_window_without_listing(sess, monkeypatch):
    main, _ = sess
    write(main, row("m1", "r1"))
    adv(sess, now=1000.0)
    append(main, row("m2", "r2"))

    def no_scandir(*a, **k):
        raise AssertionError("scandir")

    monkeypatch.setattr(os, "scandir", no_scandir)
    got = adv(sess, now=1000.0 + session_cost._RESCAN_AFTER_SEC - 1)
    monkeypatch.undo()
    assert got["usd"] == pytest.approx(2 * usd_of())
    assert got["complete"] is True
    assert cache_of(sess)["main_size"] == main.stat().st_size


def test_idless_rows_across_two_appends_counted_once_each(sess):
    main, _ = sess
    write(main, row(None, None))
    adv(sess, now=1000.0)
    append(main, row(None, None))
    got = adv(sess, now=1100.0)
    assert got["usd"] == pytest.approx(2 * usd_of())
    assert adv(sess, now=1200.0)["usd"] == pytest.approx(2 * usd_of())


def test_models_priced_at_own_rates_and_unknown_unpriced(sess):
    main, _ = sess
    write(main, row("a", "a", model=OPUS), row("b", "b", model=HAIKU),
          row("c", "c", model="mystery-1"))
    got = adv(sess)
    assert got["usd"] == pytest.approx(usd_of(OPUS) + usd_of(HAIKU))
    assert usd_of(OPUS) != usd_of(HAIKU)
    assert got["unpriced_tokens"] == 100 + 1000 + 50 + 10


def test_render_none_cases(tmp_path):
    assert session_cost.render(None) is None
    assert session_cost.render(session_cost.advance("", tmp_path / "c.json", now=1.0, byte_budget=10)) is None
    missing = session_cost.advance(str(tmp_path / "no" / "x.jsonl"), tmp_path / "c.json",
                                   now=1.0, byte_budget=10)
    assert session_cost.render(missing) is None
    assert session_cost.render({"usd": 1.234, "complete": True, "files": 1}) == "~$1.23"
    assert session_cost.render({"usd": 1.234, "complete": False, "files": 1}) == "~$1.23"


def test_usage_line_keys():
    assert session_cost.usage_line("no usage here", 0) is None
    key, model, usage, speed = session_cost.usage_line(row("m", "r"), 7)
    assert key == ("m", "r") and model == OPUS and speed is None
    assert session_cost.usage_line(row(None, None), 7)[0] == ("line", 7)


def test_quiescent_subagent_window_cleared_and_orphan_tmp_swept(sess):
    import time
    main, cache = sess
    sub = main.with_suffix("") / "subagents" / "agent-1.jsonl"
    write(main, row("m1", "r1"))
    write(sub, row("s1", "q1"))
    adv(sess, now=1000.0)
    files = cache_of(sess)["files"]
    assert files["abc/subagents/agent-1.jsonl"]["window"]
    assert files["abc.jsonl"]["window"]
    old = cache.parent / "abc.json.111.tmp"
    new = cache.parent / "abc.json.222.tmp"
    other = cache.parent / "other.json.333.tmp"
    for f in (old, new, other):
        f.write_text("x", encoding="utf-8")
    past = time.time() - 3600
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    adv(sess, now=1100.0)
    assert cache_of(sess)["fresh_until"] == 1100.0 + session_cost._RESCAN_AFTER_SEC
    files = cache_of(sess)["files"]
    assert len(files["abc/subagents/agent-1.jsonl"]["window"]) == 1
    assert files["abc.jsonl"]["window"]
    assert not old.exists() and new.exists() and other.exists()


def guard_transcripts(monkeypatch, cache: Path):
    """Fail on any open of a transcript; the cache and its tmp stay reachable."""
    real_open = open

    def guarded(path, *a, **k):
        if str(path).endswith(".jsonl"):
            raise AssertionError(f"opened {path}")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", guarded)


@pytest.mark.parametrize("now", [1001.0, 1100.0])
def test_rate_change_reprices_without_opening_a_transcript(sess, monkeypatch, now):
    main, cache = sess
    write(main, row("m1", "r1"))
    before = adv(sess, now=1000.0)["usd"]
    monkeypatch.setitem(price_table.PRICES, OPUS, {**price_table.PRICES[OPUS], "output": 40.0})
    guard_transcripts(monkeypatch, cache)
    got = adv(sess, now=now)
    assert got["usd"] == pytest.approx(usd_of()) and got["usd"] > before
    monkeypatch.undo()
    assert cache_of(sess)["usd_total"] == pytest.approx(got["usd"])


def test_new_price_row_prices_tokens_that_were_unpriced(sess, monkeypatch):
    main, cache = sess
    write(main, row("m1", "r1", model="claude-opus-9"))
    got = adv(sess, now=1000.0)
    assert got["usd"] == 0 and got["unpriced_models"] == ["opus-9"]
    assert session_cost.render(got) == "~$0.00 (no price: opus-9)"
    monkeypatch.setitem(price_table.PRICES, "claude-opus-9", {"input": 1.0, "output": 2.0})
    guard_transcripts(monkeypatch, cache)
    got = adv(sess, now=1001.0)
    assert got["usd"] > 0 and got["unpriced_models"] == [] and got["cost_note"] is None
    assert got["unpriced_tokens"] == 0


def test_changed_tier_threshold_recounts(sess, monkeypatch):
    main, _ = sess
    write(main, row("m1", "r1", model=HAIKU, inp=60_000))
    low = adv(sess, now=1000.0)["usd"]
    monkeypatch.setitem(price_table.PRICES, HAIKU,
                        {**price_table.PRICES[HAIKU], "tier_prompt_tokens": 50_000})
    got = adv(sess, now=1001.0)
    assert got["usd"] == pytest.approx(usd_of(HAIKU, inp=60_000)) and got["usd"] > low


def test_haiku_prompts_on_both_sides_of_the_tier(sess):
    main, _ = sess
    write(main, row("a", "a", model=HAIKU, inp=60_000), row("b", "b", model=HAIKU, inp=60_000),
          row("c", "c", model=HAIKU, inp=200_000))
    got = adv(sess)
    assert got["usd"] == pytest.approx(2 * usd_of(HAIKU, inp=60_000) + usd_of(HAIKU, inp=200_000))


def test_an_unpriceable_12h_write_leaves_the_models_other_messages_priced(sess):
    main, _ = sess
    usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 100, "ttl_12h_tokens": 100}
    odd = json.dumps({"requestId": "r2", "message": {"id": "m2", "model": OPUS, "usage": usage}}) + "\n"
    write(main, row("m1", "r1"), odd)
    got = adv(sess)
    assert got["usd"] == pytest.approx(usd_of())
    assert got["unpriced_tokens"] == 102


def test_a_leftover_budget_too_small_for_a_line_opens_no_further_file(sess, monkeypatch):
    main, _ = sess
    agents = main.with_suffix("") / "subagents"
    write(main, row("m1", "r1"))
    write(agents / "agent-1.jsonl", row("s1", "q1"))
    write(agents / "agent-2.jsonl", row("s2", "q2"))
    real_open, opened = open, []

    def recording(path, *a, **k):
        opened.append(Path(path).name)
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", recording)
    got = adv(sess, budget=len(row("m1", "r1").encode()) + 10)
    assert got["complete"] is False
    assert "agent-1.jsonl" in opened and "agent-2.jsonl" not in opened


def test_version_1_cache_is_recounted(sess):
    main, cache = sess
    write(main, row("m1", "r1"))
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"version": 1, "session_id": "abc", "scanned_at": 1000.0,
                                 "usd_total": 99.0, "unpriced_tokens": 0, "complete": True,
                                 "files": {}}), encoding="utf-8")
    assert adv(sess, now=1001.0)["usd"] == pytest.approx(usd_of())
    assert cache_of(sess)["version"] == 2


def test_one_hour_writes_are_priced_and_repeat_replaces(sess):
    main, _ = sess
    usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 1_000_000,
             "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    line = json.dumps({"requestId": "r", "message": {"id": "m", "model": OPUS, "usage": usage}}) + "\n"
    write(main, line, line)
    got = adv(sess)
    assert got["usd"] == pytest.approx(estimate_usd(OPUS, usage))
    assert got["usd"] > 7.9


def test_truncation_removes_the_files_groups(sess):
    main, _ = sess
    sub = main.with_suffix("") / "subagents" / "agent-1.jsonl"
    write(main, row("m1", "r1"), row("m2", "r2"))
    write(sub, row("s1", "q1", model=HAIKU))
    adv(sess, now=1000.0)
    write(main, row("m3", "r3", out=2000))
    got = adv(sess, now=1100.0)
    assert got["usd"] == pytest.approx(usd_of(out=2000) + usd_of(HAIKU))


def test_agent_second_row_after_idle_rescan_counts_once(sess):
    main, _ = sess
    sub = main.with_suffix("") / "subagents" / "agent-1.jsonl"
    write(main, row("m1", "r1"))
    write(sub, row("s1", "q1"))
    adv(sess, now=1000.0)
    adv(sess, now=1100.0)
    append(sub, row("s1", "q1", out=3000))
    got = adv(sess, now=1200.0)
    assert got["usd"] == pytest.approx(usd_of() + usd_of(out=3000))


def test_model_name_is_sanitised_and_cut(sess):
    main, _ = sess
    write(main, row("m1", "r1", model="claude-\x1b[31mevil\x07 " + "x" * 60))
    got = adv(sess)
    (name,) = got["unpriced_models"]
    assert name.startswith("[31mevil") and len(name) == 32
    assert "\x1b" not in got["cost_note"] and "\x07" not in got["cost_note"]


def test_three_unpriced_models_name_two_largest_first(sess):
    main, _ = sess
    write(main, row("a", "a", model="claude-aa", out=1), row("b", "b", model="claude-bb", out=9000),
          row("c", "c", model=None, out=500))
    append(main, json.dumps({"message": {"id": "z", "model": "<synthetic>", "usage": {}}}) + "\n")
    got = adv(sess)
    assert got["unpriced_models"] == ["bb", "unknown", "aa"]
    assert got["cost_note"] == "(no price: bb, unknown +1 more)"
    assert session_cost.price_note(["a", "b", "c"]) == "(no price: a, b +1 more)"
    assert session_cost.price_note([]) is None


@pytest.fixture
def cli_sess(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return (tmp_path / "proj" / "abc.jsonl",
            tmp_path / "settings" / "state" / "session-cost" / "abc.json")


def check_of(main, capsys):
    assert session_cost.main(["--check", str(main)]) == 0
    return json.loads(capsys.readouterr().out)


def test_check_equal_then_unequal(cli_sess, capsys):
    main, cache = cli_sess
    sub = main.with_suffix("") / "subagents" / "agent-1.jsonl"
    write(main, row("m1", "r1"), row("m1", "r1", out=5000), row("x", "x", model="claude-nope"))
    write(sub, row("m1", "r1", out=5000))
    adv(cli_sess)
    before = cache.read_bytes()
    append(main, row("m2", "r2"))
    report = check_of(main, capsys)
    assert set(report) == {"shown_usd", "full_usd", "equal", "by_model", "unpriced_models",
                           "uncounted_bytes", "cross_file_duplicates", "us_only_messages",
                           "web_searches"}
    assert report["equal"] is True
    assert report["full_usd"] == pytest.approx(2 * usd_of(out=5000))
    assert report["uncounted_bytes"] == len(row("m2", "r2").encode())
    assert report["unpriced_models"] == ["nope"]
    assert report["cross_file_duplicates"]["count"] == 1
    assert report["cross_file_duplicates"]["usd"] == pytest.approx(usd_of(out=5000))
    assert cache.read_bytes() == before

    data = json.loads(before)
    data["usd_total"] += 1.0
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert check_of(main, capsys)["equal"] is False


def test_check_without_a_cache_exits_2(cli_sess, capsys):
    main, _ = cli_sess
    write(main, row("m1", "r1"))
    assert session_cost.main(["--check", str(main)]) == 2
    assert "no cost cache" in capsys.readouterr().err


def test_repeated_catch_up_finishes_with_exit_3_then_0(cli_sess, capsys, monkeypatch):
    main, _ = cli_sess
    rows = [row(f"m{i}", f"r{i}") for i in range(7)]
    write(main, *rows)
    monkeypatch.setattr(session_cost, "CATCH_UP_BYTE_BUDGET", len(rows[0].encode()) * 2)
    codes = []
    for _ in range(10):
        codes.append(session_cost.main(["--catch-up", str(main)]))
        if codes[-1] == 0:
            break
    assert codes == [3, 3, 3, 0]
    assert capsys.readouterr().out.splitlines()[-1] == "bytes left: 0"
    assert check_of(main, capsys)["equal"] is True
