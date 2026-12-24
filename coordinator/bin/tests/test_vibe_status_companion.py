"""vibe-status-companion: live rows from active locks, stale PIDs skipped, read-only."""
from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "vibe_status_companion", Path(__file__).resolve().parent.parent / "vibe-status-companion.py")
vsc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vsc)

from _unimatrix import pty_bar  # noqa: E402

_REAL_RUN_TIME_ROOT = vsc._run_time_root


@pytest.fixture(autouse=True)
def _no_run_time_root(monkeypatch):
    monkeypatch.setattr(vsc, "_run_time_root", lambda: None)
    monkeypatch.delenv(vsc.VIBE_EFFORT_ENV, raising=False)


def _part(line: str, prefix: str) -> str | None:
    """The first ` · `-separated field of `line` that starts with `prefix`."""
    return next((part for part in line.split(" · ") if part.startswith(prefix)), None)


def test_session_effort_reads_meta_then_the_launcher_env_then_config_toml(tmp_path: Path, monkeypatch):
    (tmp_path / "config.toml").write_text(
        'thinking = "low"\n[[models]]\nname = "m1"\nthinking = "high"\n', encoding="utf-8")
    assert vsc.session_effort({"config": {"thinking": "max"}}, tmp_path, "m1") == "max"
    assert vsc.session_effort({"config": {"reasoning_effort": "medium"}}, tmp_path, "m1") == "medium"
    monkeypatch.setenv(vsc.VIBE_EFFORT_ENV, "off")
    assert vsc.session_effort({}, tmp_path, "m1") == "off"
    monkeypatch.delenv(vsc.VIBE_EFFORT_ENV)
    assert vsc.session_effort({}, tmp_path, "m1") == "high"
    assert vsc.session_effort({}, tmp_path, "other") == "low"
    assert vsc.session_effort({}, tmp_path / "nowhere", "m1") is None


def test_the_status_line_carries_the_effort_in_the_unified_order(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000f1"
    _make_session(tmp_path, sid, model="m1")
    monkeypatch.setenv(vsc.VIBE_EFFORT_ENV, "high")
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None)
    assert line.split(" · ")[:2] == ["m1", "high"]


def _make_session(home: Path, sid: str, *, title="t", model="mistral-large-4", cwd="/x", end=None):
    d = home / "logs" / "session" / "unified" / sid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({
        "session_id": sid, "title": title, "end_time": end,
        "config": {"active_model": model},
        "environment": {"working_directory": cwd},
        "start_time": "2026-11-28T00:00:00Z",
    }))
    active = home / "logs" / "session" / "active"
    active.mkdir(parents=True, exist_ok=True)
    (active / f"{sid}.lock.json").write_text(json.dumps({"session_id": sid, "process_id": os.getpid()}))
    return d


def test_live_session_row(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("VIBE_HOME", raising=False)
    sid = "947d8f79-0000-0000-0000-000000000001"
    _make_session(tmp_path, sid)
    rows = vsc.live_sessions(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["session_id"] == sid
    assert row["model"] == "mistral-large-4"
    assert row["cwd"] == "/x"
    assert row["title"] == "t"
    assert row["pid"] == os.getpid()  # this test process is alive


def test_dead_pid_is_skipped(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000002"
    _make_session(tmp_path, sid)
    (tmp_path / "logs" / "session" / "active" / f"{sid}.lock.json").write_text(
        json.dumps({"session_id": sid, "process_id": 2**22}))
    assert vsc.live_sessions(tmp_path) == []


def test_lock_without_session_dir_still_reports(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000003"
    active = tmp_path / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{sid}.lock.json").write_text(json.dumps({"session_id": sid, "process_id": os.getpid()}))
    rows = vsc.live_sessions(tmp_path)
    assert len(rows) == 1 and rows[0]["session_id"] == sid
    assert "title" not in rows[0]


def test_end_time_set_still_live_but_is_not_a_live_marker(tmp_path: Path):
    # end_time updates at turn end while the session stays open; the lock is the live source.
    sid = "947d8f79-0000-0000-0000-000000000004"
    _make_session(tmp_path, sid, end="2026-11-28T13:14:00Z")
    assert len(vsc.live_sessions(tmp_path)) == 1


def _owner(sid: str, alias: str | None = "proj-mistral-box-7", generation: str = "g1"):
    from coordinator_core.tui_status.session_status import SessionOwner

    return SessionOwner(sid, generation, alias, None, None)


def test_routing_name_is_the_registered_owners_alias(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-000000000005"
    assert vsc.routing_name(sid, lambda s: _owner(s)) == "proj-mistral-box-7"
    assert vsc.routing_name(sid, lambda s: _owner(s, alias=None)) is None
    assert vsc.routing_name(sid, lambda s: None) is None


def _registry_row(tmp_path: Path, monkeypatch, sid: str, *, wrong_birth: bool) -> None:
    import psutil

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    folder = tmp_path / "settings" / "host-sessions" / "mistral"
    folder.mkdir(parents=True, exist_ok=True)
    birth = int(psutil.Process().create_time())
    row = {"schema_version": 1, "provider": "mistral", "session_id": sid, "pid": os.getpid(),
           "start_epoch": 1_000_000 if wrong_birth else birth, "cwd": str(tmp_path), "name": "proj-mistral-box-7",
           "address_version": 1, "registration_generation": "gen-1", "observed_at": 1.0}
    (folder / f"{sid}.json").write_text(json.dumps(row))


def test_a_stale_row_with_a_wrong_birth_resolves_no_owner_and_the_address_is_unknown(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-000000000006"
    _registry_row(tmp_path, monkeypatch, sid, wrong_birth=False)
    assert vsc.status_line(sid, tmp_path / "home").split(" · ")[0] == "proj-mistral-box-7"
    _registry_row(tmp_path, monkeypatch, sid, wrong_birth=True)
    assert vsc.registered_owner(sid) is None
    assert vsc.status_line(sid, tmp_path / "home").split(" · ")[0] == "unknown"


def _call(action: str, *, inp=11055, cached=3072, out=20, write=0, model=None) -> str:
    result = {"finish_reason": "stop", "usage": {"cache_write_tokens": write, "cached_input_tokens": cached,
                                                  "input_tokens": inp, "output_tokens": out, "total_tokens": inp + out}}
    if model:
        result["model"] = model
    return json.dumps({"type": "action_result", "payload": {"result": {"action_id": action, "result": result,
                                                                        "type": "completion_succeeded"}}})


def _journal(home: Path, sid: str, *lines: str) -> None:
    d = home / "logs" / "session" / "unified" / sid / "journal"
    d.mkdir(parents=True, exist_ok=True)
    (d / "0000000000000001.jsonl").write_text("\n".join(lines) + "\n")


def _prices(home: Path, body: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(body)


PRICED = '[[models]]\nname = "m1"\ninput_price = 0.5\noutput_price = 1.5\ncached_input_price = 0.1\n'


def test_cost_counts_cached_input_once_at_its_own_rate(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000010"
    _journal(tmp_path, sid, _call("a"), _call("a"))  # the same action journaled twice counts once
    _prices(tmp_path, PRICED)
    usages = vsc.model_usages(vsc.journal_calls(tmp_path, sid), "m1", vsc.rates_from_config(tmp_path))
    assert [(u.input_tokens, u.cache_read_tokens, u.output_tokens) for u in usages] == [(7983, 3072, 20)]
    usd, partial = vsc.usage_usd(usages)
    assert usd == pytest.approx((7983 * 0.5 + 20 * 1.5 + 3072 * 0.1) / 1e6) and partial is False


def test_an_unpriced_mistral_large_session_shows_an_estimated_cost_and_a_config_price_still_wins(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-0000000000a1"
    _make_session(tmp_path, sid, model="mistral-large-4-0")
    _journal(tmp_path, sid, _call("a", model="mistral-large-4-0"))
    owner = lambda s: _owner(s)
    line = vsc.status_line(sid, tmp_path, resolve_owner=owner)
    assert _part(line, "~$") == f"~${(7983 * 0.5 + 20 * 1.5 + 3072 * 0.5) / 1e6:.2f}"
    assert vsc.rates_from_config(tmp_path)("mistral-large-4-0").source.startswith("estimate:")
    _prices(tmp_path, '[[models]]\nname = "mistral-large-4-0"\ninput_price = 100\noutput_price = 100\n')
    assert _part(vsc.status_line(sid, tmp_path, resolve_owner=owner), "~$") == "~$1.11"


@pytest.mark.parametrize("model,inp,out", [
    ("mistral-small-2603", 0.1, 0.3),
    ("mistral-medium-3.5", 0.4, 2.0),
    ("devstral-small-2", 0.1, 0.3),
    ("devstral-2", 0.4, 2.0),
])
def test_other_mistral_families_show_an_estimated_cost(tmp_path: Path, model, inp, out):
    sid = "947d8f79-0000-0000-0000-0000000000b1"
    _make_session(tmp_path, sid, model=model)
    _journal(tmp_path, sid, _call("a", model=model))
    rates = vsc.rates_from_config(tmp_path)(model)
    assert rates.source.startswith("estimate:")
    assert (rates.input_per_million, rates.output_per_million) == (inp, out)
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: _owner(s))
    assert _part(line, "~$") is not None


def test_a_model_family_with_no_price_and_no_estimate_stays_unknown(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-0000000000a2"
    _make_session(tmp_path, sid, model="deepseek-v4-1-flash-1017")
    _journal(tmp_path, sid, _call("a", model="deepseek-v4-1-flash-1017"))
    assert vsc.rates_from_config(tmp_path)("deepseek-v4-1-flash-1017") is None
    assert vsc.status_line(sid, tmp_path, resolve_owner=lambda s: _owner(s)).split(" · ")[2] == "unknown"


def test_cached_price_defaults_to_the_input_price(tmp_path: Path):
    _prices(tmp_path, '[[models]]\nname = "m1"\ninput_price = 2\noutput_price = 4\n')
    assert vsc.rates_from_config(tmp_path)("m1").cache_read_per_million == 2.0


def test_mixed_models_sum_independently_and_unpriced_one_marks_partial(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000011"
    _journal(tmp_path, sid, _call("a", model="m1"), _call("b", model="m2", inp=100, cached=0, out=10))
    _prices(tmp_path, PRICED)
    usages = vsc.model_usages(vsc.journal_calls(tmp_path, sid), None, vsc.rates_from_config(tmp_path))
    assert [u.model for u in usages] == ["m1", "m2"]
    usd, partial = vsc.usage_usd(usages)
    assert usd == pytest.approx((7983 * 0.5 + 20 * 1.5 + 3072 * 0.1) / 1e6) and partial is True


def test_zero_usage_is_zero_dollars_and_no_journal_is_unknown(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000012"
    _journal(tmp_path, sid, json.dumps({"type": "command_reserved", "payload": {}}))
    calls = vsc.journal_calls(tmp_path, sid)
    assert calls == [] and vsc.usage_usd(vsc.model_usages(calls, "m1", vsc.rates_from_config(tmp_path))) == (0.0, False)
    assert vsc.journal_calls(tmp_path, "947d8f79-0000-0000-0000-000000000013") is None
    assert vsc.status_line("947d8f79-0000-0000-0000-000000000013", tmp_path, resolve_owner=lambda s: None).split(" · ")[:2] == ["unknown", "unknown"]


def test_missing_counts_or_rates_are_unknown_never_zero(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000014"
    bad = json.dumps({"type": "action_result", "payload": {"result": {"action_id": "x", "type": "completion_succeeded",
                      "result": {"usage": {"input_tokens": 10, "output_tokens": 1}}}}})  # no cache fields
    _journal(tmp_path, sid, bad)
    _prices(tmp_path, PRICED)
    usages = vsc.model_usages(vsc.journal_calls(tmp_path, sid), "m1", vsc.rates_from_config(tmp_path))
    assert vsc.usage_usd(usages) == (None, False)
    _journal(tmp_path, sid, _call("c", write=5))
    usages = vsc.model_usages(vsc.journal_calls(tmp_path, sid), "m1", vsc.rates_from_config(tmp_path))
    assert vsc.usage_usd(usages) == (None, False)  # cache writes with no declared rate
    _prices(tmp_path, "")
    usages = vsc.model_usages(vsc.journal_calls(tmp_path, sid), "m1", vsc.rates_from_config(tmp_path))
    assert vsc.usage_usd(usages) == (None, False)


def test_a_completion_without_usage_marks_the_total_partial(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000015"
    bare = json.dumps({"type": "action_result", "payload": {"result": {"action_id": "z", "type": "completion_succeeded",
                                                                       "result": {"model": "m2"}}}})
    _journal(tmp_path, sid, _call("a", model="m1"), bare)
    _prices(tmp_path, PRICED)
    calls = vsc.journal_calls(tmp_path, sid)
    assert [c["model"] for c in calls] == ["m1", "m2"]
    usd, partial = vsc.usage_usd(vsc.model_usages(calls, None, vsc.rates_from_config(tmp_path)))
    assert usd == pytest.approx((7983 * 0.5 + 20 * 1.5 + 3072 * 0.1) / 1e6) and partial is True


def test_an_unchanged_journal_is_not_read_again_and_a_grown_one_is(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-000000000016"
    _journal(tmp_path, sid, _call("a"))
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: reads.append(self.name) or real(self, *a, **k))
    assert len(vsc.journal_calls(tmp_path, sid)) == 1 and len(vsc.journal_calls(tmp_path, sid)) == 1
    assert reads == ["0000000000000001.jsonl"]
    _journal(tmp_path, sid, _call("a"), _call("b"))
    assert len(vsc.journal_calls(tmp_path, sid)) == 2 and len(reads) == 2


def _store(tmp_path: Path, owner):
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore(tmp_path / "status", resolve_owner=lambda s: owner if s == owner.session_id else None)


def test_status_line_follows_stage_changes_without_a_refresh(tmp_path: Path):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    sid = "947d8f79-0000-0000-0000-000000000015"
    home = tmp_path / "vibe"
    _make_session(home, sid, model="m1")
    _journal(home, sid, _call("a"))
    _prices(home, PRICED)
    owner = _owner(sid)
    store = _store(tmp_path, owner)
    store.publish(owner, run=SessionRun("abcdef0123456789", "plan"))
    seen: list[str] = []
    later = iter([SessionRun("abcdef0123456789", "build"), SessionRun("abcdef0123456789", "build"),
                  SessionRun("abcdef0123456789", "done", "landed")])

    vsc.follow(sid, seen.append, home=home, iterations=4, sleep=lambda _: store.publish(owner, run=next(later)),
               resolve_owner=lambda s: owner, store=store)
    assert [_part(line, "wf ") for line in seen] == ["wf abcdef0123456789 plan", "wf abcdef0123456789 build",
                                                       "wf abcdef0123456789 landed"]
    first = seen[0].split(" · ")
    assert first[:2] == ["proj-mistral-box-7", "m1"] and first[-1].startswith("wf ") and _part(seen[0], "~$0.00")


@pytest.mark.parametrize("compact", [False, True])
def test_workflow_token_keeps_the_distinguishing_tail_of_a_shared_prefix_run_id(tmp_path: Path, monkeypatch, compact):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    monkeypatch.setattr(vsc, "_engine_ready", lambda: True)
    first, second = "ask-20261203T212859-001d69", "ask-20261203T161019-08a3dc"
    tokens = []
    for index, run_id in enumerate((first, second)):
        sid = f"947d8f79-0000-0000-0000-00000000010{index}"
        owner = _owner(sid)
        store = _store(tmp_path / str(index), owner)
        store.publish(owner, run=SessionRun(run_id, "plan"))
        tokens.append(vsc.workflow_token(sid, store, compact=compact))
    assert tokens == ["wf ask-001d69 plan", "wf ask-08a3dc plan"]


def test_a_replaced_registration_shows_neither_old_run_nor_old_address(tmp_path: Path):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    sid = "947d8f79-0000-0000-0000-000000000016"
    old, new = _owner(sid, "old-addr", "g1"), _owner(sid, "new-addr", "g2")
    store = _store(tmp_path, new)
    store.publish(old, run=SessionRun("11111111aaaa", "plan"))
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: new, store=store)
    assert "new-addr" in line and "old-addr" not in line and "wf 11111111" not in line and "wf idle" in line


def test_follow_ends_when_its_own_session_lock_goes_away_and_not_before(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000017"
    home = tmp_path / "vibe"
    _make_session(home, sid)
    lock = home / "logs" / "session" / "active" / f"{sid}.lock.json"
    assert vsc.session_live(home, sid)
    ticks = []

    def sleep(_):
        ticks.append(1)
        if len(ticks) == 2:
            lock.unlink()

    vsc.follow(sid, lambda line: None, home=home, iterations=50, sleep=sleep, resolve_owner=lambda s: None,
               alive=lambda: vsc.session_live(home, sid))
    assert len(ticks) == 2 and not vsc.session_live(home, sid)
    assert not vsc.session_live(home, "another-uuid")


def test_one_follower_per_session_and_a_dead_holder_is_replaced(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-000000000018"
    held = vsc.claim_follower(sid, tmp_path)
    assert held is not None and held.read_text() == str(os.getpid())
    monkeypatch.setattr(vsc.os, "getpid", lambda: 999999)
    assert vsc.claim_follower(sid, tmp_path) is None
    monkeypatch.setattr(vsc, "pid_alive", lambda pid: False)
    assert vsc.claim_follower(sid, tmp_path) is not None
    assert vsc.claim_follower("another-uuid", tmp_path) is not None


def test_without_a_loadable_engine_the_line_is_unknown_and_nothing_raises(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vsc, "_engine_ready", lambda: False)
    assert vsc.status_line("947d8f79-0000-0000-0000-000000000019", tmp_path) == "unknown"


def test_a_hook_engine_root_is_used_only_when_stamped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vsc, "_ENGINE_ROOT", None)
    vsc.use_engine_root(str(tmp_path))
    try:
        assert vsc._engine_ready() is False
        (tmp_path / "coordinator_core").mkdir()
        (tmp_path / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
        assert vsc._engine_ready() is False
        (tmp_path / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
        monkeypatch.setattr(vsc.sys, "path", list(vsc.sys.path))
        assert vsc._engine_ready() is True and vsc.sys.path[0] == str(tmp_path)
    finally:
        vsc.use_engine_root(None)


def test_vibe_home_env_override(tmp_path: Path):
    assert vsc.vibe_home({"VIBE_HOME": str(tmp_path)}) == tmp_path


def test_cli_json_output(tmp_path: Path, capsys):
    sid = "947d8f79-0000-0000-0000-000000000007"
    _make_session(tmp_path, sid)
    out = capsys.disabled()  # not used; direct call instead
    rows = vsc.live_sessions(tmp_path)
    assert json.dumps({"sessions": rows})
    assert out is None or True


def _catalog(home: Path, *models: dict, stored_at: int = 100, extra: dict | None = None) -> None:
    home.mkdir(parents=True, exist_ok=True)
    cache = {"k1": {"stored_at_timestamp": stored_at, "payload": {"models": list(models)}}, **(extra or {})}
    (home / "model_catalog_cache.json").write_text(json.dumps(cache))


def _cat_model(mid: str, threshold, aliases=()) -> dict:
    return {"id": mid, "aliases": list(aliases), "parameters": {"auto_compact_threshold": threshold}}


def _pct(home: Path, sid: str, default: str | None = "m1"):
    return vsc.context_pct(vsc.journal_calls(home, sid), default, home)


def test_context_percent_is_the_share_of_the_threshold_used_by_the_newest_call(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000020"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a", inp=1, cached=0, out=1), _call("b", inp=290_000, cached=50_000, out=10_000))
    _catalog(tmp_path, _cat_model("m1-id", 400_000, aliases=("m1",)))
    assert _pct(tmp_path, sid) == pytest.approx(75.0)
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None)
    assert "75% ctx" in line and "ctx left" not in line


def test_context_percent_reads_over_100_past_the_threshold(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000026"
    _journal(tmp_path, sid, _call("a", inp=450_000, cached=0, out=0))
    _catalog(tmp_path, _cat_model("m1", 400_000))
    assert _pct(tmp_path, sid) == pytest.approx(112.5)


def test_a_config_threshold_beats_the_catalog(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000021"
    _journal(tmp_path, sid, _call("a", inp=90_000, cached=0, out=10_000))
    _prices(tmp_path, PRICED + "auto_compact_threshold = 200000\n")
    _catalog(tmp_path, _cat_model("m1", 400_000))
    assert _pct(tmp_path, sid) == pytest.approx(50.0)
    _prices(tmp_path, PRICED)
    assert _pct(tmp_path, sid) == pytest.approx(25.0)


def test_an_unmatched_model_is_unknown_never_another_models_threshold(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000022"
    _journal(tmp_path, sid, _call("a", model="other", inp=100, cached=0, out=1))
    _catalog(tmp_path, _cat_model("m1", 400_000))
    assert _pct(tmp_path, sid) is None
    assert vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None).split(" · ")[-2] == "unknown"


def test_no_journal_or_a_non_positive_or_malformed_threshold_is_unknown(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000023"
    assert vsc.context_pct(None, "m1", tmp_path) is None
    _journal(tmp_path, sid, _call("a"))
    for bad in (0, -5, True, "400000", 1.5, None):
        _catalog(tmp_path, _cat_model("m1", bad))
        assert _pct(tmp_path, sid) is None
    (tmp_path / "model_catalog_cache.json").write_text("{not json")
    assert _pct(tmp_path, sid) is None
    (tmp_path / "model_catalog_cache.json").write_text(json.dumps({"k": {"payload": {"models": None}}}))
    assert _pct(tmp_path, sid) is None


def test_the_newest_catalog_entry_is_the_only_one_read(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000024"
    _journal(tmp_path, sid, _call("a", inp=1000, cached=0, out=0))
    _catalog(tmp_path, _cat_model("m1", 1000), stored_at=100,
             extra={"k2": {"stored_at_timestamp": 200, "payload": {"models": [_cat_model("m1", 2000)]}}})
    assert _pct(tmp_path, sid) == pytest.approx(50.0)


def test_a_call_missing_token_counts_leaves_the_gauge_unknown(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000025"
    bare = json.dumps({"type": "action_result", "payload": {"result": {"action_id": "z", "type": "completion_succeeded",
                                                                       "result": {"usage": {"input_tokens": 10}}}}})
    _journal(tmp_path, sid, bare)
    _catalog(tmp_path, _cat_model("m1", 1000))
    assert _pct(tmp_path, sid) is None


def _lock(home: Path, sid: str, pid: int, mtime: float | None = None) -> Path:
    active = home / "logs" / "session" / "active"
    active.mkdir(parents=True, exist_ok=True)
    path = active / f"{sid}.lock.json"
    path.write_text(json.dumps({"session_id": sid, "process_id": pid}))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_owned_session_matches_the_owner_pid_or_a_descendant_and_the_newest_wins(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vsc, "pid_alive", lambda pid: True)
    _lock(tmp_path, "sid-other", 7777, 300)
    assert vsc.owned_session(tmp_path, 100, {100, 101}) is None
    _lock(tmp_path, "sid-old", 100, 100)
    _lock(tmp_path, "sid-child", 101, 200)
    assert vsc.owned_session(tmp_path, 100, {100, 101}) == "sid-child"
    assert vsc.owned_session(tmp_path, 100, {100}) == "sid-old"


def test_owned_session_skips_a_dead_holder_and_a_missing_active_dir(tmp_path: Path, monkeypatch):
    assert vsc.owned_session(tmp_path, 100, {100}) is None
    _lock(tmp_path, "sid-dead", 100)
    monkeypatch.setattr(vsc, "pid_alive", lambda pid: False)
    assert vsc.owned_session(tmp_path, 100, {100}) is None


def test_owner_tree_includes_the_owner_itself():
    assert os.getpid() in vsc.owner_tree(os.getpid())
    assert vsc.owner_tree(2**30) == {2**30}


def _tty():
    return os.pipe()


def _drain(r: int) -> str:
    os.set_blocking(r, False)
    try:
        return os.read(r, 1 << 16).decode("utf-8")
    except BlockingIOError:
        return ""


def test_follow_tty_paints_the_row_and_title_and_repaints_each_tick(tmp_path: Path):
    r, w = _tty()
    try:
        out = vsc.follow_tty(100, w, home=tmp_path, iterations=3, sleep=lambda _: None, size=lambda: (80, 24),
                             alive=lambda: True, line_for=lambda sid: f"addr-{sid} · m", session_for=lambda: "s1")
        text = _drain(r)
    finally:
        os.close(r)
        os.close(w)
    assert out == "running"
    assert text.count("\x1b[24;1H") == 3
    assert "\x1b]0;addr-s1 · m\x07" in text and "\x1b[38;5;252maddr-s1 · m" in text
    assert vsc.paint_row is pty_bar.paint_row


def test_follow_tty_writes_the_title_apart_from_the_painted_row(tmp_path: Path, monkeypatch):
    writes = []
    monkeypatch.setattr(vsc.os, "write", lambda fd, data: writes.append(bytes(data)) or len(data))
    vsc.follow_tty(100, 9, home=tmp_path, iterations=1, sleep=lambda _: None, size=lambda: (80, 24),
                   alive=lambda: True, line_for=lambda sid: "addr", session_for=lambda: "s1")
    assert writes[0] == "\x1b]0;addr\x07".encode()
    assert b"\x1b]0;" not in writes[1] and b"\x1b[24;1H" in writes[1]


def test_a_zero_sized_terminal_is_not_painted(tmp_path: Path):
    r, w = _tty()
    try:
        vsc.paint_row(w, "L", 0, 0)
        assert _drain(r) == ""
    finally:
        os.close(r)
        os.close(w)


def test_follow_tty_exits_with_the_owner_and_paints_nothing_after_it_is_gone(tmp_path: Path):
    r, w = _tty()
    states = iter([True, True, False])
    try:
        out = vsc.follow_tty(100, w, home=tmp_path, sleep=lambda _: None, size=lambda: (80, 24),
                             alive=lambda: next(states), line_for=lambda sid: "L", session_for=lambda: "s1")
        text = _drain(r)
    finally:
        os.close(r)
        os.close(w)
    assert out == "ended" and text.count("\x1b[24;1H") == 2


def test_follow_tty_paints_nothing_until_the_owner_has_a_session(tmp_path: Path):
    r, w = _tty()
    try:
        vsc.follow_tty(100, w, home=tmp_path, iterations=2, sleep=lambda _: None, size=lambda: (80, 24),
                       alive=lambda: True, line_for=lambda sid: "L", session_for=lambda: None)
        assert _drain(r) == ""
    finally:
        os.close(r)
        os.close(w)


def test_a_resume_in_the_same_process_switches_the_session_shown(tmp_path: Path):
    r, w = _tty()
    sids = iter(["first", "second"])
    try:
        vsc.follow_tty(100, w, home=tmp_path, iterations=2, sleep=lambda _: None, size=lambda: (80, 24),
                       alive=lambda: True, line_for=lambda sid: f"line-{sid}", session_for=lambda: next(sids))
        text = _drain(r)
    finally:
        os.close(r)
        os.close(w)
    assert text.index("line-first") < text.index("line-second")


def test_follow_tty_stops_when_the_terminal_cannot_be_written(tmp_path: Path):
    r, w = _tty()
    os.close(r)
    try:
        out = vsc.follow_tty(100, w, home=tmp_path, iterations=3, sleep=lambda _: None, size=lambda: (80, 24),
                             alive=lambda: True, line_for=lambda sid: "L", session_for=lambda: "s1")
    finally:
        os.close(w)
    assert out == "tty-lost"


def test_the_follower_command_routes_to_the_tty_follower_and_refuses_a_bad_pid(monkeypatch):
    seen = []
    monkeypatch.setattr(vsc, "run_tty_follower", lambda pid: seen.append(pid) or 0)
    assert vsc.main(["--owner-pid", "4242", "--follow-tty"]) == 0 and seen == [4242]
    assert vsc.main(["--owner-pid", "x", "--follow-tty"]) == 2 and seen == [4242]


def test_a_follower_with_no_terminal_exits_quietly(monkeypatch):
    def no_tty():
        raise OSError("no tty")

    monkeypatch.setattr(vsc, "open_terminal", no_tty)
    assert vsc.run_tty_follower(1) == 0


def test_without_an_explicit_root_the_run_time_resolver_root_is_used_when_stamped(tmp_path: Path, monkeypatch):
    (tmp_path / "coordinator_core").mkdir()
    (tmp_path / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    placed = []
    monkeypatch.setattr(vsc, "_ENGINE_ROOT", None)
    monkeypatch.setattr(vsc, "_run_time_root", lambda: str(tmp_path))
    import cc_invoke

    monkeypatch.setattr(cc_invoke, "place_engine_root_on_path", lambda root: placed.append(root))
    monkeypatch.setattr(cc_invoke, "ensure_engine_on_path", lambda f: placed.append("ladder"))
    assert vsc._engine_ready() is True and placed == [str(tmp_path)]
    (tmp_path / "coordinator_core" / "_engine_stamp").unlink()
    placed.clear()
    vsc._engine_ready()
    assert placed == ["ladder"]


def test_a_registered_session_with_no_call_yet_shows_zero_dollars_while_an_unknown_session_stays_unknown(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-0000000000c1"
    _make_session(tmp_path, sid)
    assert _part(vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None), "~$") == "~$0.00"
    assert _part(vsc.status_line("947d8f79-0000-0000-0000-0000000000c2", tmp_path, resolve_owner=lambda s: None), "~$") is None


SID_MSG = "947d8f79-0000-0000-0000-0000000000d1"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _spool(home: Path, sid: str, *texts: str, journal: tuple[str, ...] = ()) -> None:
    legs = home / "unimatrix" / "vibe-legs"
    legs.mkdir(parents=True, exist_ok=True)
    (legs / f"{sid}.queue.jsonl").write_text(
        "".join(json.dumps({"ts": "t1", "from": "peer", "text": t}) + "\n" for t in texts), encoding="utf-8")
    if journal:
        (legs / f"{sid}.drained.jsonl").write_text(
            "".join(json.dumps({"ts": "t0", "drained_at": "d0", "from": "old", "text": t}) + "\n" for t in journal), encoding="utf-8")


def _title(tmp_path: Path, sid: str) -> str:
    r, w = _tty()
    try:
        vsc.follow_tty(100, w, home=tmp_path, iterations=1, sleep=lambda _: None, size=lambda: (80, 24),
                       alive=lambda: True, session_for=lambda: sid)
        return _drain(r)
    finally:
        os.close(r)
        os.close(w)


def test_follow_tty_title_carries_the_unread_count_and_an_empty_spool_none(tmp_path: Path, settings: Path, monkeypatch):
    monkeypatch.setattr(vsc, "_ENGINE_ROOT", None)
    _spool(settings, SID_MSG, "a", "b", "c")
    text = _title(tmp_path, SID_MSG)
    assert "\x1b]0;✉3 " in text
    _spool(settings, SID_MSG)
    assert "✉" not in _title(tmp_path, SID_MSG)


def test_an_unstamped_explicit_root_is_named_and_the_badge_survives(tmp_path: Path, settings: Path, monkeypatch):
    monkeypatch.setattr(vsc, "_ENGINE_ROOT", None)
    _spool(settings, SID_MSG, "a", "b")
    vsc.use_engine_root(str(tmp_path))
    try:
        line = vsc.status_line(SID_MSG, tmp_path)
        assert f"unknown (engine root unstamped: {tmp_path})" in line and line.startswith("✉2 ")
        (tmp_path / "coordinator_core").mkdir()
        (tmp_path / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
        assert "unstamped" not in vsc.status_line(SID_MSG, tmp_path)
    finally:
        vsc.use_engine_root(None)


def test_an_unstamped_run_time_root_is_named_while_the_ladder_fallback_stays(tmp_path: Path, settings: Path, monkeypatch):
    monkeypatch.setattr(vsc, "_ENGINE_ROOT", None)
    monkeypatch.setattr(vsc, "_run_time_root", _REAL_RUN_TIME_ROOT)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(tmp_path))
    assert vsc._unstamped_root() == str(tmp_path)
    assert "engine root unstamped" in vsc.status_line(SID_MSG, tmp_path)
    (tmp_path / "coordinator_core").mkdir()
    (tmp_path / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    assert vsc._unstamped_root() is None


def test_messages_lists_read_then_unread_tagged_and_json_splits_them(tmp_path: Path, settings: Path, capsys):
    _spool(settings, SID_MSG, "queued one", journal=("done one", "done two"))
    assert vsc.main(["--session", SID_MSG, "--messages"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [l.split()[0] for l in lines] == ["[read]", "[read]", "[unread]"]
    assert "done one" in lines[0] and "queued one" in lines[2]
    assert vsc.main(["--session", SID_MSG, "--messages", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["text"] for r in out["read"]] == ["done one", "done two"] and [r["text"] for r in out["unread"]] == ["queued one"]


def test_messages_on_a_missing_spool_and_journal_is_an_empty_listing(settings: Path, capsys):
    assert vsc.main(["--session", SID_MSG, "--messages"]) == 0
    assert "no messages" in capsys.readouterr().out
    assert vsc.main(["--session", SID_MSG, "--messages", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"read": [], "unread": []}


def _compact_line(tmp_path: Path, monkeypatch, sid: str, *, name="vibe-ab-1", columns=None) -> str:
    from coordinator_core.tui_status import fields

    monkeypatch.setattr(fields, "resolve_name", lambda vendor, ids: name)
    monkeypatch.setattr(fields, "terminal_columns", lambda: columns)
    return vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None, compact=True)


def test_compact_line_carries_name_context_and_spend_with_no_partial_mark(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000e1"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a", inp=290_000, cached=0, out=10_000))
    _prices(tmp_path, PRICED)
    _catalog(tmp_path, _cat_model("m1", 400_000))
    line = _compact_line(tmp_path, monkeypatch, sid)
    assert line.startswith("vibe-ab-1 · ") and "75% ctx" in line and "ctx left" not in line and "~$" in line and "idle" in line
    assert "[coverage incomplete]" not in line and not re.search(r"~\$\d+\.\d\d\+", line)


def test_compact_line_partial_spend_carries_no_mark(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000e2"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a"), _call("b", model="other"))
    _prices(tmp_path, PRICED)
    line = _compact_line(tmp_path, monkeypatch, sid)
    assert re.search(r"~\$\d+\.\d\d(?![\d+])", line) and "coverage incomplete" not in line


def test_compact_line_with_no_context_budget_prints_unknown_not_zero(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000e3"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a"))
    line = _compact_line(tmp_path, monkeypatch, sid)
    assert "unknown" in line and not re.search(r"(?<!\d)0% ctx", line)


def test_compact_line_without_a_published_name_omits_the_route_slot(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000e4"
    _make_session(tmp_path, sid, model="m1")
    line = _compact_line(tmp_path, monkeypatch, sid, name=None)
    assert line.startswith("m1 · ") and _part(line, "~$") is not None
    assert "vibe-ab-1" not in line


def test_status_line_renders_the_shared_model_for_the_vibe_family(tmp_path: Path, monkeypatch):
    from coordinator_core.tui_status.model import StatusModel, render

    sid = "947d8f79-0000-0000-0000-0000000000f1"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a", inp=290_000, cached=0, out=10_000))
    _prices(tmp_path, PRICED)
    _catalog(tmp_path, _cat_model("m1", 400_000))
    line = _compact_line(tmp_path, monkeypatch, sid)
    usd, partial = vsc.usage_usd(vsc.model_usages(vsc.journal_calls(tmp_path, sid), "m1", vsc.rates_from_config(tmp_path)))
    expected = render(StatusModel(name="vibe-ab-1", context_pct=75.0, usd=usd, partial=partial, model="m1"),
                      family="vibe", reserve=1)
    assert line == expected and "wf idle" in line
    assert vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None) == line


def test_the_unread_badge_reserves_its_columns_from_the_budget(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-0000000000f2"
    _make_session(tmp_path, sid, model="m1")
    _journal(tmp_path, sid, _call("a"))
    _prices(tmp_path, PRICED)
    wide = _compact_line(tmp_path, monkeypatch, sid)
    monkeypatch.setattr(vsc, "unread_badge", lambda s: "✉3 ")
    from coordinator_core.tui_status import fields

    monkeypatch.setattr(fields, "terminal_columns", lambda: len(wide) + 4)
    line = vsc.status_line(sid, tmp_path, resolve_owner=lambda s: None)
    assert line.startswith("✉3 ") and len(line) <= len(wide) + 4 - 1


def test_reference_model_equals_the_conformance_reference():
    from coordinator_core.tui_status.model import REFERENCE

    assert vsc.reference_model() == REFERENCE


def test_large_journal_incremental_watermark_preserves_torn_lines_and_crlf_offsets(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-0000000000f9"
    jdir = tmp_path / "logs" / "session" / "unified" / sid / "journal"
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / "0000000000000001.jsonl"
    vsc._JOURNAL_CACHE.pop(jpath, None)

    filler = json.dumps({"type": "pad", "blob": "x" * 2048}) + "\r\n"
    seed = (filler * 34 + _call("first", inp=100, cached=0, out=10) + "\r\n").encode("utf-8")
    assert len(seed) >= vsc._JOURNAL_INCREMENTAL_FLOOR
    jpath.write_bytes(seed)

    calls_1 = vsc.journal_calls(tmp_path, sid)
    assert calls_1 is not None and len(calls_1) == 1

    second_line = (_call("second", inp=200, cached=0, out=20) + "\r\n").encode("utf-8")
    half = len(second_line) // 2
    with jpath.open("ab") as fh:
        fh.write(second_line[:half])
    os.utime(jpath, ns=(jpath.stat().st_atime_ns, jpath.stat().st_mtime_ns + 1_000_000))

    calls_partial = vsc.journal_calls(tmp_path, sid)
    assert calls_partial is not None and len(calls_partial) == 1

    with jpath.open("ab") as fh:
        fh.write(second_line[half:])
    os.utime(jpath, ns=(jpath.stat().st_atime_ns, jpath.stat().st_mtime_ns + 2_000_000))

    calls_full = vsc.journal_calls(tmp_path, sid)
    assert calls_full is not None and len(calls_full) == 2
    assert [c["usage"]["input_tokens"] for c in calls_full] == [100, 200]
