"""Tests for coordinator_core.ops.rag_freshness."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops import rag_freshness as rf


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    """No test reads the real settings home, so no real serve/CURRENT can change a result."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _verdict(state, remedy=("project-rag", "refresh")):
    return lambda repo: rf.FreshnessVerdict(state=state, remedy=remedy, source="stub")


@pytest.mark.parametrize("state", ["stale", "absent"])
def test_stale_or_absent_queues_one_refresh(tmp_path, state):
    calls = []
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict(state), spawn_fn=lambda a, c: calls.append((a, c)), marker_root=tmp_path / "m"
    )
    assert out["state"] == state and out["refresh_queued"] is True
    assert calls == [(["project-rag", "refresh"], str(tmp_path))]


@pytest.mark.parametrize("state", ["fresh", "unknown"])
def test_fresh_or_unknown_queues_nothing(tmp_path, state):
    calls = []
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict(state), spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is False and calls == []


def test_live_marker_suppresses_spawn_and_expired_marker_allows_one(tmp_path):
    calls = []
    kw = dict(verdict_fn=_verdict("stale"), spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m")
    assert rf.freshness_precondition(str(tmp_path), now=1000.0, **kw)["refresh_queued"] is True
    live = rf.freshness_precondition(str(tmp_path), now=1000.0 + rf.MARKER_TTL_SECONDS - 1, **kw)
    assert live["refresh_queued"] is False and "already queued" in live["message"]
    assert len(calls) == 1
    expired = rf.freshness_precondition(str(tmp_path), now=1000.0 + rf.MARKER_TTL_SECONDS + 1, **kw)
    assert expired["refresh_queued"] is True and len(calls) == 2


def test_missing_settings_home_is_typed_refusal_failing_open(tmp_path, monkeypatch):
    import coordinator_core._settings_home as sh

    def boom():
        raise RuntimeError("unset")

    monkeypatch.setattr(sh, "settings_home", boom)
    with pytest.raises(rf.FreshnessRefusal) as ei:
        rf.queue_refresh(str(tmp_path), ["x"], spawn_fn=lambda a, c: None)
    assert ei.value.key == rf.SETTINGS_HOME_KEY and rf.SETTINGS_HOME_KEY in str(ei.value)
    out = rf.freshness_precondition(str(tmp_path), verdict_fn=_verdict("stale"), spawn_fn=lambda a, c: None)
    assert out["refresh_queued"] is False and rf.SETTINGS_HOME_KEY in out["message"]


def test_spawn_failure_fails_open_and_clears_marker(tmp_path):
    def bad(a, c):
        raise OSError("nope")

    root = tmp_path / "m"
    out = rf.freshness_precondition(str(tmp_path), verdict_fn=_verdict("absent"), spawn_fn=bad, marker_root=root)
    assert out["refresh_queued"] is False and "spawn failed" in out["message"]
    calls = []
    again = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("absent"), spawn_fn=lambda a, c: calls.append(a), marker_root=root
    )
    assert again["refresh_queued"] is True and len(calls) == 1


def test_verdict_failure_fails_open(tmp_path):
    def bad(repo):
        raise RuntimeError("down")

    out = rf.freshness_precondition(str(tmp_path), verdict_fn=bad, marker_root=tmp_path / "m")
    assert out["state"] == "unknown" and out["refresh_queued"] is False


def test_stale_without_remedy_queues_nothing(tmp_path):
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("stale", remedy=()), spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is False and "no remedy" in out["message"]


def _fixture():
    path = Path(__file__).parent / "fixtures" / "rag_freshness_verdict_v1.json"
    return json.loads(path.read_text(encoding="utf-8"))


_admit_extra_kwargs: list = []


def _fake_capacity(monkeypatch, events, admitted=True):
    from coordinator_core.bash_guards import _heavy_command_class as cap

    _admit_extra_kwargs.clear()

    monkeypatch.setattr(cap, "_load_box_memory_host", lambda: "host")

    def admit(key, peak, host=None, register_pid=None, **kw):
        events.append(("admit", key))
        _admit_extra_kwargs.append(kw)
        return cap.SpawnAdmission(admitted, "held" if not admitted else "ok", key, peak)

    monkeypatch.setattr(cap, "admit_before_spawn", admit)
    monkeypatch.setattr(cap, "register_spawn", lambda key, peak, pid, host=None: events.append(("register", key)))
    monkeypatch.setattr(cap, "release_spawn", lambda key, pid, host=None: events.append(("release", key)))


def _popen(monkeypatch, events, seen):
    def fake(argv, **kw):
        events.append(("popen", None))
        seen.update(argv=argv, **kw)
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(subprocess, "Popen", fake)


@pytest.mark.parametrize(
    "slug,state,queued_argv,action",
    [
        ("repo_stale", "stale", True, "refresh_from_release"),
        ("repo_absent", "absent", False, "register_publish_repo"),
        ("repo_current", "fresh", False, "none"),
        ("repo_unknown", "unknown", False, ""),
    ],
)
def test_fixture_rows_map_to_states(slug, state, queued_argv, action):
    v = rf.verdict_from_reply(_fixture(), [slug])
    assert v.state == state and v.action == action and bool(v.remedy) is queued_argv


def test_register_publish_repo_is_surfaced_never_spawned(tmp_path):
    out = rf.freshness_precondition(
        str(tmp_path),
        verdict_fn=lambda r: rf.verdict_from_reply(_fixture(), ["repo_absent"]),
        spawn_fn=lambda a, c: pytest.fail("spawned"),
        marker_root=tmp_path / "m",
    )
    assert out["state"] == "absent" and out["refresh_queued"] is False and "set-publish-repo" in out["message"]


def _mutated(fn):
    reply = copy.deepcopy(_fixture())
    fn(reply["repos"][0])
    return reply


@pytest.mark.parametrize(
    "reply",
    [
        {**_fixture(), "schema_version": 2},
        {**_fixture(), "schema_version": True},
        {**_fixture(), "schema_version": "1"},
        {"repos": []},
        [],
        _mutated(lambda r: r.update(verdict="weird")),
        _mutated(lambda r: r.update(reason="brand_new_reason")),
        _mutated(lambda r: r.update(reason=None)),
        _mutated(lambda r: r["remedy"].update(action="rebuild_everything")),
        _mutated(lambda r: r["remedy"].update(action="none")),
        _mutated(lambda r: r["remedy"].update(argv=[])),
        _mutated(lambda r: r.pop("remedy")),
    ],
)
def test_unrecognised_or_malformed_reply_reads_unknown_and_queues_nothing(tmp_path, reply):
    v = rf.verdict_from_reply(reply, ["repo_stale"])
    assert v.state == "unknown" and not v.remedy
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=lambda r: v, spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is False


def test_current_with_reason_or_action_is_not_fresh():
    reply = copy.deepcopy(_fixture())
    cur = reply["repos"][2]
    cur["reason"] = "behind_head"
    assert rf.verdict_from_reply(reply, ["repo_current"]).state == "unknown"
    cur["reason"] = None
    cur["remedy"]["action"] = "refresh_from_release"
    assert rf.verdict_from_reply(reply, ["repo_current"]).state == "unknown"


def test_row_selection_requires_exactly_one_match():
    assert rf.verdict_from_reply(_fixture(), ["nobody"]).state == "unknown"
    assert rf.verdict_from_reply(_fixture(), ["repo_stale", "repo_current"]).state == "unknown"
    assert rf.verdict_from_reply({"schema_version": 1, "repos": []}, ["repo_stale"]).state == "unknown"


def _rag(monkeypatch, found=True):
    import coordinator_core.install.rag_fleet_registration as reg

    monkeypatch.setattr(
        reg, "detect_example_retrieval_repo", lambda: SimpleNamespace(root=Path("/opt/rag"), interpreter="/opt/rag/py") if found else None
    )
    monkeypatch.setattr(rf, "_slugs_for", lambda root: ["repo_stale"])


def test_missing_cache_reads_unknown_and_queues_one_verdict_spawn(tmp_path, monkeypatch):
    _rag(monkeypatch)
    spawns = []
    kw = dict(
        spawn_fn=lambda a, c: pytest.fail("remedy spawned"),
        verdict_spawn_fn=lambda a, c: spawns.append(a),
        marker_root=tmp_path / "m",
        now=1000.0,
    )
    out = rf.freshness_precondition(str(tmp_path), **kw)
    assert out["state"] == "unknown" and out["refresh_queued"] is False
    rf.freshness_precondition(str(tmp_path), **kw)
    assert len(spawns) == 1 and spawns[0][1:5] == ["-P", "-m", "coordinator_core.ops.rag_freshness", "--fetch"]
    rf.freshness_precondition(str(tmp_path), **{**kw, "now": 1000.0 + rf.VERDICT_MARKER_TTL_SECONDS + 1})
    assert len(spawns) == 2


def test_unresolvable_cli_reads_unknown_and_spawns_nothing(tmp_path, monkeypatch):
    _rag(monkeypatch, found=False)
    out = rf.freshness_precondition(
        str(tmp_path), verdict_spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m"
    )
    assert out["state"] == "unknown" and out["refresh_queued"] is False
    assert rf.fetch_and_cache(str(tmp_path), marker_root=tmp_path / "m") == "failed: cli_unresolved"


def test_live_cache_is_read_without_spawn_and_queues_remedy(tmp_path, monkeypatch):
    _rag(monkeypatch)
    cache = rf._marker_path(str(tmp_path), tmp_path / "m", ".verdict.json")
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"fetched_at": 1000.0, "reply": _fixture()}), encoding="utf-8")
    remedies = []
    out = rf.freshness_precondition(
        str(tmp_path),
        spawn_fn=lambda a, c: remedies.append(a),
        verdict_spawn_fn=lambda a, c: pytest.fail("verdict respawned on a live cache"),
        marker_root=tmp_path / "m",
        now=1000.0 + rf.VERDICT_CACHE_TTL_SECONDS - 1,
    )
    assert out["state"] == "stale" and out["refresh_queued"] is True
    assert remedies == [["/opt/rag/bin/python3", "/opt/rag/project_rag_cli.py", "refresh-from-release", "--repo", "repo_stale"]]
    spawns = []
    expired = rf.freshness_precondition(
        str(tmp_path),
        spawn_fn=lambda a, c: pytest.fail("remedy on expired cache"),
        verdict_spawn_fn=lambda a, c: spawns.append(a),
        marker_root=tmp_path / "m",
        now=1000.0 + rf.VERDICT_CACHE_TTL_SECONDS + 1,
    )
    assert expired["state"] == "unknown" and len(spawns) == 1


def test_local_rebuild_queues_only_with_semantic_scope_none(tmp_path):
    scoped = rf.verdict_from_reply(_fixture(), ["repo_rebuild_none"])
    assert scoped.state == "stale" and scoped.action == "local_rebuild"
    assert list(scoped.remedy) == _fixture()["repos"][4]["remedy"]["argv"]
    calls = []
    kw = dict(spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m", now=1000.0)
    assert rf.freshness_precondition(str(tmp_path), verdict_fn=lambda r: scoped, **kw)["refresh_queued"] is True
    assert rf.freshness_precondition(str(tmp_path), verdict_fn=lambda r: scoped, **kw)["refresh_queued"] is False
    assert calls == [list(scoped.remedy)]
    full = rf.verdict_from_reply(_fixture(), ["repo_rebuild_full"])
    assert full.state == "stale" and full.action == "local_rebuild" and not full.remedy
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=lambda r: full, spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m2"
    )
    assert out["refresh_queued"] is False
    eq = copy.deepcopy(_fixture())
    eq["repos"][5]["remedy"]["argv"].append("--semantic-scope=none")
    assert rf.verdict_from_reply(eq, ["repo_rebuild_full"]).remedy


def test_worker_queues_the_remedy_it_fetched_once(tmp_path, monkeypatch):
    _rag(monkeypatch)
    root = tmp_path / "m"
    reply = _fixture()
    run = lambda argv, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(reply))
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run, now=1000.0) == "written"
    calls = []
    kw = dict(spawn_fn=lambda a, c: calls.append(a), marker_root=root, now=1000.0)
    assert rf.queue_cached_remedy(str(tmp_path), **kw) is True
    assert rf.queue_cached_remedy(str(tmp_path), **kw) is False
    assert len(calls) == 1 and calls[0][2] == "refresh-from-release"


def test_worker_queues_nothing_for_a_current_cache(tmp_path, monkeypatch):
    _rag(monkeypatch)
    monkeypatch.setattr(rf, "_slugs_for", lambda root: ["repo_current"])
    root = tmp_path / "m"
    rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=lambda a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(_fixture())), now=1000.0)
    assert rf.queue_cached_remedy(str(tmp_path), spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=root, now=1000.0) is False


def test_current_cache_with_moved_head_is_expired(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    _rag(monkeypatch)
    monkeypatch.setattr(rf, "_slugs_for", lambda root: ["repo_current"])
    cache = rf._marker_path(str(tmp_path), tmp_path / "m", ".verdict.json")
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"fetched_at": 1000.0, "reply": _fixture()}), encoding="utf-8")
    spawns = []
    kw = dict(verdict_spawn_fn=lambda a, c: spawns.append(a), marker_root=tmp_path / "m", now=1001.0)
    monkeypatch.setattr(git_state, "head_sha", lambda repo, fresh=False: "e648350842df" + "0" * 28)
    assert rf.freshness_precondition(str(tmp_path), **kw)["state"] == "fresh" and spawns == []
    monkeypatch.setattr(git_state, "head_sha", lambda repo, fresh=False: "f" * 40)
    assert rf.freshness_precondition(str(tmp_path), **kw)["state"] == "unknown"
    assert len(spawns) == 1


def test_a_verdict_whose_head_commit_never_matches_head_expires_once_per_fetch(tmp_path, monkeypatch):
    from coordinator_core.git import git_state

    _rag(monkeypatch)
    monkeypatch.setattr(rf, "_slugs_for", lambda root: ["repo_current"])
    head = {"v": "a" * 40}
    monkeypatch.setattr(git_state, "head_sha", lambda repo, fresh=False: head["v"])
    root = tmp_path / "m"
    run = lambda argv, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(_fixture()))
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run, now=1000.0) == "written"
    cache = rf._marker_path(str(tmp_path), root, ".verdict.json")
    assert json.loads(cache.read_text(encoding="utf-8"))["head"] == "a" * 40
    spawns = []
    kw = dict(verdict_spawn_fn=lambda a, c: spawns.append(a), marker_root=root)
    for offset in (1.0, rf.VERDICT_MARKER_TTL_SECONDS + 2.0, 2 * rf.VERDICT_MARKER_TTL_SECONDS + 3.0):
        assert rf.freshness_precondition(str(tmp_path), now=1000.0 + offset, **kw)["state"] == "fresh"
    assert spawns == []
    head["v"] = "b" * 40
    assert rf.freshness_precondition(str(tmp_path), now=1001.0, **kw)["state"] == "unknown"
    assert len(spawns) == 1


def test_fetch_and_cache_writes_only_on_clean_json_exit(tmp_path, monkeypatch):
    _rag(monkeypatch)
    seen = {}

    def run(code, out):
        def fn(argv, **kw):
            seen.update(argv=argv, **kw)
            return SimpleNamespace(returncode=code, stdout=out)

        return fn

    root = tmp_path / "m"
    cache = rf._marker_path(str(tmp_path), root, ".verdict.json")
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run(1, json.dumps(_fixture()))) == "failed: exit 1"
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run(0, "not json")) == "failed: non-json stdout"
    assert not cache.exists()
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run(0, json.dumps(_fixture())), now=5.0) == "written"
    assert json.loads(cache.read_text(encoding="utf-8"))["fetched_at"] == 5.0
    assert seen["argv"] == ["/opt/rag/py", str(Path("/opt/rag") / "project_rag_cli.py"), "freshness-verdict", "--cwd", str(tmp_path)]
    assert seen["shell"] is False


def test_verdict_spawn_is_admitted_closed_argv_detached(monkeypatch, tmp_path):
    events, seen = [], {}
    _fake_capacity(monkeypatch, events)
    _popen(monkeypatch, events, seen)
    rf.default_verdict_spawn_fn(rf._worker_argv(str(tmp_path)), str(tmp_path))
    assert [e[0] for e in events] == ["admit", "popen", "register", "release"]
    assert events[0][1] == rf.VERDICT_ADMISSION_KEY
    assert _admit_extra_kwargs == [{}]
    assert isinstance(seen["argv"], list) and not seen.get("shell")
    assert seen["stdin"] is subprocess.DEVNULL and seen["cwd"] == str(tmp_path)
    assert all(seen[k] == v for k, v in rf.detach_kwargs(low_priority=True).items())


def test_remedy_spawn_is_admitted_and_held_admission_never_spawns(monkeypatch, tmp_path):
    events, seen = [], {}
    _fake_capacity(monkeypatch, events)
    _popen(monkeypatch, events, seen)
    rf.default_spawn_fn(["a", "b"], str(tmp_path))
    assert events[0] == ("admit", rf.REMEDY_ADMISSION_KEY) and seen["argv"][:2] == ["a", "b"]
    assert seen["argv"][2] == "--workers" and int(seen["argv"][3]) >= 1  # the box-capacity worker cap is always applied
    assert _admit_extra_kwargs == [{}]
    held, popens = [], []
    _fake_capacity(monkeypatch, held, admitted=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popens.append(a))
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("stale", remedy=("x",)), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is False and "spawn failed" in out["message"] and popens == []


def test_spawn_with_owner_set_records_one_ledger_entry_and_registers_child_pid(monkeypatch, tmp_path):
    from coordinator_core.ops import engine_children

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(engine_children.OWNER_ENV, "777:1.0")
    monkeypatch.setattr(engine_children.sys, "platform", "linux")
    events, seen = [], {}
    registered = []
    _fake_capacity(monkeypatch, events)
    from coordinator_core.bash_guards import _heavy_command_class as cap

    monkeypatch.setattr(cap, "register_spawn", lambda key, peak, pid, host=None: registered.append(pid))
    _popen(monkeypatch, events, seen)
    rf.default_spawn_fn(["a", "b"], str(tmp_path))
    entries = engine_children._read_entries(engine_children.ledger_path("777:1.0"))
    assert [e["pid"] for e in entries] == [4242]
    assert registered == [4242]
    assert engine_children.OWNER_ENV not in seen["env"]


def test_spawn_without_owner_writes_no_ledger(monkeypatch, tmp_path):
    from coordinator_core.ops import engine_children

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(engine_children.OWNER_ENV, raising=False)
    events, seen = [], {}
    _fake_capacity(monkeypatch, events)
    _popen(monkeypatch, events, seen)
    rf.default_spawn_fn(["a", "b"], str(tmp_path))
    assert not (tmp_path / "home" / engine_children.LEDGER_KEY).exists()


def test_detach_kwargs_branches():
    assert rf.detach_kwargs("posix") == {"start_new_session": True}
    flags = rf.detach_kwargs("nt")["creationflags"]
    assert flags & 0x08000000 and flags & 0x00000200 and not flags & 0x00000008 and "start_new_session" not in rf.detach_kwargs("nt")


def test_booked_peak_scales_with_workers():
    assert rf.remedy_peak_gib(8) > rf.remedy_peak_gib(2) > rf.remedy_peak_gib(1) > rf.REMEDY_PEAK_GIB - 1e-9
    assert rf.remedy_peak_gib(4) == rf.REMEDY_PEAK_GIB + 4 * rf.REMEDY_PER_WORKER_GIB


def test_spawn_is_low_priority():
    assert rf.detach_kwargs("nt", low_priority=True)["creationflags"] & 0x4000
    assert not rf.detach_kwargs("nt")["creationflags"] & 0x4000
    assert "preexec_fn" not in rf.detach_kwargs("posix", low_priority=True)
    calls = []
    import os as _os
    if _os.name != "nt":
        orig, orig_get = _os.setpriority, _os.getpriority
        try:
            _os.setpriority = lambda which, who, prio: calls.append((which, who, prio))
            _os.getpriority = lambda which, who: 0
            rf.lower_child_priority(4242)
        finally:
            _os.setpriority, _os.getpriority = orig, orig_get
        assert calls == [(_os.PRIO_PROCESS, 4242, rf.REMEDY_NICE)]


def test_default_spawn_caps_workers_books_peak_and_lowers_priority(monkeypatch, tmp_path):
    events, seen, peaks = [], {}, []
    _fake_capacity(monkeypatch, events)
    from coordinator_core.bash_guards import _heavy_command_class as cap

    def admit(key, peak, host=None, register_pid=None, **kw):
        peaks.append(peak)
        return cap.SpawnAdmission(True, "ok", key, peak)

    monkeypatch.setattr(cap, "admit_before_spawn", admit)
    monkeypatch.setattr(rf, "_box_capacity", lambda: (16, 20.0))
    _popen(monkeypatch, events, seen)
    lowered = []
    monkeypatch.setattr(rf, "lower_child_priority", lowered.append)
    rf.default_spawn_fn(["rag", "reindex", "--workers", "16"], str(tmp_path))
    assert rf.worker_cap(16, 20.0) == 4
    assert seen["argv"][-2:] == ["--workers", "4"]
    assert seen["env"][rf.WORKERS_ENV] == "4"
    assert peaks == [rf.remedy_peak_gib(4)]
    assert "preexec_fn" not in seen and len(lowered) == 1


def test_worker_cap_limits_by_cores_and_ram():
    assert rf.worker_cap(16, None) == 4
    assert rf.worker_cap(16, 10.0) == 2
    assert rf.worker_cap(2, 3.0) == 1
    assert rf.cap_remedy_workers(["r"], 3) == (["r", "--workers", "3"], 3)
    assert rf.cap_remedy_workers(["r", "--workers=9"], 3) == (["r", "--workers=3"], 3)
    assert rf.cap_remedy_workers(["r", "--workers", "2"], 3) == (["r", "--workers", "2"], 2)


def test_hold_skips_spawn_and_logs_advisory(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rf, "hold_reason", lambda: "Unreal build running")
    calls = []
    assert rf.queue_refresh(str(tmp_path), ["rag", "x"], spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m") is False
    assert calls == []
    assert "Unreal build running" in capsys.readouterr().err
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("stale"), spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m"
    )
    assert calls == [] and "Unreal build running" in out["message"]


def _set_window(monkeypatch, tmp_path, minutes):
    import json as _json
    from datetime import datetime, timedelta, timezone

    from coordinator_core import machine_resolver, quiet_window
    from coordinator_core.testing.registry_sandbox import sandbox_registry_dir

    sandbox_registry_dir(monkeypatch, tmp_path / "reg")
    expires = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    machine_resolver.registry_set(quiet_window.KEY, _json.dumps({"owner": "bench", "reason": "timing", "expires_at": expires}))


def test_open_window_holds_remedy_naming_its_key(tmp_path, monkeypatch, capsys):
    from coordinator_core import quiet_window

    _set_window(monkeypatch, tmp_path, 10)
    calls = []
    assert rf.queue_refresh(str(tmp_path), ["rag", "x"], spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m") is False
    assert calls == []
    assert quiet_window.KEY in capsys.readouterr().err
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("stale"), spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m"
    )
    assert calls == [] and quiet_window.KEY in out["message"] and "bench" in out["message"]


def test_expired_window_holds_nothing(tmp_path, monkeypatch):
    _set_window(monkeypatch, tmp_path, -5)
    calls = []
    assert rf.hold_reason() is None
    assert rf.queue_refresh(str(tmp_path), ["rag", "x"], spawn_fn=lambda a, c: calls.append(a), marker_root=tmp_path / "m") is True
    assert calls == [["rag", "x"]]


def test_hold_key_alone_names_itself_over_an_open_window(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver

    _set_window(monkeypatch, tmp_path, 10)
    machine_resolver.registry_set(rf.HOLD_KEY, "Unreal build running")
    assert rf.hold_key() == rf.HOLD_KEY and rf.hold_reason() == "Unreal build running"


def test_open_window_skips_verdict_worker_and_reads_unknown(tmp_path, monkeypatch):
    _rag(monkeypatch)
    _set_window(monkeypatch, tmp_path, 10)
    out = rf.freshness_precondition(
        str(tmp_path), verdict_spawn_fn=lambda a, c: pytest.fail("verdict worker spawned"), marker_root=tmp_path / "m", now=1000.0
    )
    assert out["state"] == "unknown" and out["refresh_queued"] is False


def test_expired_window_still_starts_verdict_worker(tmp_path, monkeypatch):
    _rag(monkeypatch)
    _set_window(monkeypatch, tmp_path, -5)
    spawns = []
    rf.freshness_precondition(
        str(tmp_path), verdict_spawn_fn=lambda a, c: spawns.append(a), marker_root=tmp_path / "m", now=1000.0
    )
    assert len(spawns) == 1


def test_rag_freshness_hold_alone_still_starts_verdict_worker(tmp_path, monkeypatch):
    from coordinator_core import machine_resolver
    from coordinator_core.testing.registry_sandbox import sandbox_registry_dir

    _rag(monkeypatch)
    sandbox_registry_dir(monkeypatch, tmp_path / "reg")
    machine_resolver.registry_set(rf.HOLD_KEY, "Unreal build running")
    spawns = []
    rf.freshness_precondition(
        str(tmp_path), verdict_spawn_fn=lambda a, c: spawns.append(a), marker_root=tmp_path / "m", now=1000.0
    )
    assert len(spawns) == 1


def test_default_verdict_spawn_lowers_child_priority(monkeypatch, tmp_path):
    events, seen, lowered = [], {}, []
    _fake_capacity(monkeypatch, events)
    _popen(monkeypatch, events, seen)
    monkeypatch.setattr(rf, "lower_child_priority", lowered.append)
    rf.default_verdict_spawn_fn(rf._worker_argv(str(tmp_path)), str(tmp_path))
    assert len(lowered) == 1


_ARGS = ["refresh-from-release", "--repo", "repo_stale"]


def _serve_dir(tmp_path):
    return tmp_path / "settings-home" / "project-rag" / "serve"


def _make_version(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "project_rag_cli.py").write_text("", encoding="utf-8")
    return folder


def _point(tmp_path, name):
    serve = _serve_dir(tmp_path)
    serve.mkdir(parents=True, exist_ok=True)
    (serve / "CURRENT").write_text(name, encoding="utf-8")


def _served(tmp_path, name="v1"):
    folder = _make_version(_serve_dir(tmp_path) / name)
    _point(tmp_path, name + "\n")
    return folder.resolve()


def _served_argv(folder, args=_ARGS):
    return ["/opt/rag/py", str(folder / "project_rag_cli.py"), *args]


def _served_env(monkeypatch):
    _rag(monkeypatch)
    monkeypatch.setattr(rf, "hold_reason", lambda: None)


def _reply_with(argv):
    return _mutated(lambda r: r["remedy"].update(argv=argv))


def test_main_fetch_runs_verdict_and_remedy_from_the_served_folder(tmp_path, monkeypatch):
    _served_env(monkeypatch)
    folder = _served(tmp_path)
    ran, spawned = [], []

    def run(argv, **kw):
        ran.append((argv, kw["cwd"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps(_fixture()))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(rf, "default_spawn_fn", lambda a, c: spawned.append(a))
    assert rf.main(["--fetch", str(tmp_path)]) == 0
    assert ran == [
        (["/opt/rag/py", str(folder / "project_rag_cli.py"), "freshness-verdict", "--cwd", str(tmp_path)], str(folder))
    ]
    assert spawned == [_served_argv(folder)]


@pytest.mark.parametrize(
    "program",
    [
        ["/other/bin/example-retrieval-repo-cli"],
        ["C:\\other\\Scripts\\example-retrieval-repo-cli.exe"],
        ["/other/pinned-rag"],
        ["project-rag-cli"],
        ["/other/python3", "/other/project_rag_cli.py"],
        ["C:\\other\\python.exe", "C:\\other\\project_rag_cli.py"],
        ["/other/project_rag_cli.py"],
    ],
)
def test_every_program_form_is_replaced_by_the_served_script(tmp_path, monkeypatch, program):
    _served_env(monkeypatch)
    folder = _served(tmp_path)
    spawned = []
    verdict = rf.verdict_from_reply(_reply_with(program + _ARGS), ["repo_stale"])
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=lambda r: verdict, spawn_fn=lambda a, c: spawned.append(a), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is True and spawned == [_served_argv(folder)]


@pytest.mark.parametrize(
    "argv",
    [
        ["/other/python3", "/other/other_script.py", *_ARGS],
        ["/other/python3", "-m", "project_rag_cli", *_ARGS],
        ["python", "rag", *_ARGS],
        ["/other/example-retrieval-repo-cli"],
    ],
)
def test_unidentifiable_program_spawns_nothing_and_says_why(tmp_path, monkeypatch, capsys, argv):
    _served_env(monkeypatch)
    _served(tmp_path)
    verdict = rf.verdict_from_reply(_reply_with(argv), ["repo_stale"])
    kw = dict(spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m", now=1000.0)
    out = rf.freshness_precondition(str(tmp_path), verdict_fn=lambda r: verdict, **kw)
    assert out["refresh_queued"] is False and "cannot tell the program" in out["message"]
    cache = rf._marker_path(str(tmp_path), tmp_path / "m", ".verdict.json")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"fetched_at": 1000.0, "reply": _reply_with(argv)}), encoding="utf-8")
    assert rf.queue_cached_remedy(str(tmp_path), **kw) is False
    assert "cannot tell the program" in capsys.readouterr().err


def test_no_interpreter_with_a_served_folder_spawns_nothing(tmp_path, monkeypatch):
    _rag(monkeypatch, found=False)
    monkeypatch.setattr(rf, "hold_reason", lambda: None)
    _served(tmp_path)
    out = rf.freshness_precondition(
        str(tmp_path), verdict_fn=_verdict("stale"), spawn_fn=lambda a, c: pytest.fail("spawned"), marker_root=tmp_path / "m"
    )
    assert out["refresh_queued"] is False and "not queued" in out["message"]


def test_live_marker_skips_the_served_rewrite(tmp_path, monkeypatch):
    _served_env(monkeypatch)
    _served(tmp_path)
    kw = dict(spawn_fn=lambda a, c: None, marker_root=tmp_path / "m", now=1000.0)
    assert rf.queue_refresh(str(tmp_path), ["project-rag-cli", *_ARGS], **kw) is True
    monkeypatch.setattr(rf, "_served_remedy", lambda remedy: pytest.fail("rewritten"))
    assert rf.queue_refresh(str(tmp_path), ["project-rag-cli", *_ARGS], **kw) is False


def test_served_folder_is_read_again_when_the_cached_remedy_is_queued(tmp_path, monkeypatch):
    _served_env(monkeypatch)
    _served(tmp_path, "v1")
    root = tmp_path / "m"
    run = lambda argv, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(_fixture()))
    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run, now=1000.0) == "written"
    newer = _served(tmp_path, "v2")
    spawned = []
    out = rf.freshness_precondition(
        str(tmp_path), spawn_fn=lambda a, c: spawned.append(a), marker_root=root, now=1000.0
    )
    assert out["refresh_queued"] is True and spawned == [_served_argv(newer)]


def _no_current(tmp_path):
    _make_version(_serve_dir(tmp_path) / "v1")


def _unreadable_current(tmp_path):
    (_serve_dir(tmp_path) / "CURRENT").mkdir(parents=True)


def _undecodable_current(tmp_path):
    _serve_dir(tmp_path).mkdir(parents=True)
    (_serve_dir(tmp_path) / "CURRENT").write_bytes(b"\xff\xfe\x00")


def _folder_without_cli(tmp_path):
    (_serve_dir(tmp_path) / "v1").mkdir(parents=True)
    _point(tmp_path, "v1")


def _serve_itself(tmp_path):
    _make_version(_serve_dir(tmp_path))
    _point(tmp_path, ".")


def _absolute_outside(tmp_path):
    _point(tmp_path, str(_make_version(tmp_path / "outside")))


def _dotdot_outside(tmp_path):
    _make_version(_serve_dir(tmp_path).parent / "outside")
    _point(tmp_path, "../outside")


def _sibling_prefix(tmp_path):
    _make_version(_serve_dir(tmp_path).parent / "serve-other")
    _point(tmp_path, "../serve-other")


def _link_outside(tmp_path):
    target = _make_version(tmp_path / "outside")
    _serve_dir(tmp_path).mkdir(parents=True)
    try:
        (_serve_dir(tmp_path) / "linked").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("OS refuses to create a link")
    _point(tmp_path, "linked")


@pytest.mark.parametrize(
    "arrange",
    [
        _no_current,
        _unreadable_current,
        _undecodable_current,
        lambda p: _point(p, "  \n"),
        lambda p: _point(p, "missing"),
        _folder_without_cli,
        _serve_itself,
        _absolute_outside,
        _dotdot_outside,
        _sibling_prefix,
        _link_outside,
        "no_settings_home",
    ],
)
def test_without_a_valid_served_folder_root_and_argv_are_unchanged(tmp_path, monkeypatch, arrange):
    _served_env(monkeypatch)
    if arrange == "no_settings_home":
        import coordinator_core._settings_home as sh

        def boom():
            raise RuntimeError("unset")

        _served(tmp_path)
        monkeypatch.setattr(sh, "settings_home", boom)
    else:
        arrange(tmp_path)
    assert rf.served_rag_root() is None
    root = tmp_path / "m"
    ran, spawned = [], []

    def run(argv, **kw):
        ran.append((argv[1], kw["cwd"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps(_fixture()))

    assert rf.fetch_and_cache(str(tmp_path), marker_root=root, run_fn=run, now=1000.0) == "written"
    assert ran == [(str(Path("/opt/rag") / "project_rag_cli.py"), str(Path("/opt/rag")))]
    assert rf.queue_cached_remedy(str(tmp_path), spawn_fn=lambda a, c: spawned.append(a), marker_root=root, now=1000.0)
    assert spawned == [_fixture()["repos"][0]["remedy"]["argv"]]
