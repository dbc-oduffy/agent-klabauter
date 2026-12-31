
from __future__ import annotations

import sys
import uuid

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.hooks import preuse_search_dispatch as m


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path_factory.mktemp("settings-home")))


def _ctx(envelope: dict) -> str:
    return (envelope.get("hookSpecificOutput") or {}).get("additionalContext") or ""


def test_a_marked_worker_gets_no_example_retrieval_repo_advice(indexed_repo, monkeypatch) -> None:
    from coordinator_core.hooks import guard_engine_corpus_only as guard

    sid = str(uuid.uuid4())
    monkeypatch.setattr(guard, "is_marked", lambda payload: payload.get("agent_id") == "marked")
    assert not _ctx(m._handler(_payload(indexed_repo, session_id=sid, agent_id="marked")))
    assert "this repo has a code index" in _ctx(m._handler(_payload(indexed_repo, session_id=sid, agent_id="other")))


@pytest.fixture
def indexed_repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    rag = tmp_path / ".project-rag"
    rag.mkdir()
    (rag / "graph.db").write_bytes(b"")
    (tmp_path / "pkg").mkdir()
    return tmp_path


_SCOPED = object()


def _payload(repo, tool: str = "Grep", pattern: str = "foo", session_id=None, agent_id=None, path=_SCOPED):
    """`path` defaults to a scoped subpath of the repo (a bare Grep from the repo root is denied); None omits it."""
    tool_input = {"pattern": pattern}
    if path is _SCOPED:
        path = str(Path(repo) / "pkg")
    if path is not None:
        tool_input["path"] = path
    p = {
        "tool_name": tool,
        "tool_input": tool_input,
        "session_id": session_id or str(uuid.uuid4()),
        "cwd": str(repo),
    }
    if agent_id:
        p["agent_id"] = agent_id
    return p


def test_general_fires_once_per_agent(indexed_repo) -> None:
    sid = str(uuid.uuid4())
    first = _ctx(m._handler(_payload(indexed_repo, pattern="some text", session_id=sid)))
    assert "this repo has a code index" in first
    assert _ctx(m._handler(_payload(indexed_repo, pattern="other", session_id=sid))) == ""
    sub = _ctx(m._handler(_payload(indexed_repo, pattern="x", session_id=sid, agent_id="a1b2")))
    assert "this repo has a code index" in sub


def test_glob_gets_general_only(indexed_repo) -> None:
    out = _ctx(m._handler(_payload(indexed_repo, tool="Glob", pattern="_resolve_registry_key")))
    assert out == f"[coordinator] {m._GENERAL_ADVICE}"


@pytest.mark.parametrize(
    "pattern, shape_text",
    [
        ("_resolve_registry_key", 'this-repo symbol(name="_resolve_registry_key")'),
        (r"\b_resolve_registry_key\b", 'this-repo symbol(name="_resolve_registry_key")'),
        ("resolveRegistryKey", 'this-repo symbol(name="resolveRegistryKey")'),
        (r"_resolve_registry_key\(", 'this-repo relations(target="_resolve_registry_key", kind="calls", direction="in")'),
        ("def _resolve_registry_key", "definition: this-repo symbol("),
        (r"def\s+_resolve_registry_key", "definition: this-repo symbol("),
        (r"^class\s+Foo", "definition: this-repo symbol("),
    ],
)
def test_shape_classifiers(indexed_repo, pattern, shape_text) -> None:
    assert shape_text in _ctx(m._handler(_payload(indexed_repo, pattern=pattern)))


@pytest.mark.parametrize("pattern", ["TODO", "import", "error", "foo.*bar", "a_b", "def"])
def test_non_symbol_patterns_get_no_shape(indexed_repo, pattern) -> None:
    out = _ctx(m._handler(_payload(indexed_repo, pattern=pattern)))
    assert "symbol(name=" not in out and "relations(target=" not in out


def test_shape_fires_once_per_agent(indexed_repo) -> None:
    sid = str(uuid.uuid4())
    m._handler(_payload(indexed_repo, pattern="_alpha_beta", session_id=sid))
    assert _ctx(m._handler(_payload(indexed_repo, pattern="_gamma_delta", session_id=sid))) == ""
    assert "Callers of `gamma_delta`" in _ctx(m._handler(_payload(indexed_repo, pattern=r"gamma_delta\(", session_id=sid)))


def test_search_path_resolves_index(indexed_repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    elsewhere = tmp_path_factory.mktemp("unindexed")
    out = _ctx(m._handler(_payload(elsewhere, pattern="x", path=str(indexed_repo / "pkg"))))
    assert "this repo has a code index" in out


def test_unindexed_repo_is_silent(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".project-rag").mkdir()
    assert m._handler(_payload(tmp_path, pattern="_resolve_registry_key")) == m.no_advisory()


def test_state_json_without_graph_db_is_silent(indexed_repo) -> None:
    (indexed_repo / ".project-rag" / "state.json").write_text("{}")
    (indexed_repo / ".project-rag" / "graph.db").unlink()
    assert m._handler(_payload(indexed_repo)) == m.no_advisory()


def test_synthetic_session_id_is_silent(indexed_repo) -> None:
    assert m._handler(_payload(indexed_repo, session_id="probe")) == m.no_advisory()


def test_other_tools_are_silent(indexed_repo) -> None:
    assert m._handler(_payload(indexed_repo, tool="Bash")) == m.no_advisory()


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    monkeypatch.setattr(m.em_turn_count, "record_launch", lambda params: seen.append(params))
    return seen


def test_read_records_the_launch_and_answers_nothing(indexed_repo, recorded) -> None:
    out = m._handler(_payload(indexed_repo, tool="Read", pattern="_resolve_registry_key"))
    assert out == m.no_advisory()
    assert len(recorded) == 1


@pytest.mark.parametrize("tool", ["Grep", "Glob"])
def test_search_records_the_launch_beside_the_rag_advice(indexed_repo, recorded, tool) -> None:
    out = _ctx(m._handler(_payload(indexed_repo, tool=tool, pattern="some text")))
    assert "this repo has a code index" in out
    assert len(recorded) == 1


def test_launch_record_not_reached_for_synthetic_session_or_other_tool(indexed_repo, recorded) -> None:
    assert m._handler(_payload(indexed_repo, session_id="probe")) == m.no_advisory()
    assert m._handler(_payload(indexed_repo, tool="Bash")) == m.no_advisory()
    assert recorded == []


def test_the_door_saves_the_session_record(indexed_repo, tmp_path: Path) -> None:
    from coordinator_core.session import em_turn_count as etc

    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b'{"type":"assistant","message":{"role":"assistant","id":"m1"}}\n')
    sid = str(uuid.uuid4())
    payload = _payload(indexed_repo, tool="Read", session_id=sid)
    payload["transcript_path"] = str(transcript)
    assert m._handler(payload) == m.no_advisory()
    assert etc.load_state(etc.state_path(str(indexed_repo), sid), transcript)["turns"] == 1


def test_launch_record_failure_keeps_example_retrieval_repo_advice(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(params):
        raise RuntimeError("x")

    monkeypatch.setattr(m.em_turn_count, "_record_launch", boom)
    assert "this repo has a code index" in _ctx(m._handler(_payload(indexed_repo)))


def test_kill_switch(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(m._KILL_SWITCH, "1")
    assert m._handler(_payload(indexed_repo)) == m.no_advisory()


def test_advice_fits_message_register() -> None:
    assert len(m._GENERAL_ADVICE) <= 280
    for shape in m.SHAPES:
        assert len(shape.advice.format(symbol="x" * 40, sidx=" Offline: .structural-index/symbols.ndjson.")) <= 280


@pytest.mark.parametrize(
    "pattern, shape_text",
    [
        (r"^(def|class) ", "File outline: this-repo outline("),
        (r"^\s*def\b", "File outline: this-repo outline("),
        ("^timeout:", 'config key: this-repo symbol(name="timeout")'),
        ('"plugin_root":', 'config key: this-repo symbol(name="plugin_root")'),
        ("coordinator.dayBranch =", 'config key: this-repo symbol(name="coordinator.dayBranch")'),
    ],
)
def test_outline_and_config_key_shapes(indexed_repo, pattern, shape_text) -> None:
    assert shape_text in _ctx(m._handler(_payload(indexed_repo, pattern=pattern)))


@pytest.mark.parametrize("pattern", ["TODO:", "Note:", "a:"])
def test_prose_markers_are_not_config_keys(indexed_repo, pattern) -> None:
    assert "config key" not in _ctx(m._handler(_payload(indexed_repo, pattern=pattern)))


def _settings_index(monkeypatch, tmp_path_factory, repo_name) -> None:
    home = tmp_path_factory.mktemp("settings-index")
    root = home / "project-rag" / "indexes" / repo_name.replace("-", "_") / "root"
    root.mkdir(parents=True)
    (root / "graph.db").write_bytes(b"")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))


def test_worker_gets_advisory_once_for_out_of_repo_index(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path_factory.mktemp("work") / "my-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg").mkdir()
    _settings_index(monkeypatch, tmp_path_factory, "my-repo")
    sid = str(uuid.uuid4())
    first = m._handler(_payload(repo, pattern="some text", session_id=sid, agent_id="w1", path=str(repo / "pkg")))
    assert "this repo has a code index" in _ctx(first)
    assert "permissionDecision" not in (first.get("hookSpecificOutput") or {})
    second = m._handler(_payload(repo, pattern="other", session_id=sid, agent_id="w1"))
    assert _ctx(second) == ""
    assert "permissionDecision" not in (second.get("hookSpecificOutput") or {})
    assert "this repo has a code index" in _ctx(
        m._handler(_payload(repo, pattern="other", session_id=sid, agent_id="w2"))
    )


def test_out_of_repo_index_for_other_repo_is_silent(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path_factory.mktemp("work") / "my-repo"
    (repo / ".git").mkdir(parents=True)
    _settings_index(monkeypatch, tmp_path_factory, "another-repo")
    assert m._handler(_payload(repo, pattern="some text", agent_id="w1")) == m.no_advisory()


def test_structural_index_named_only_when_present(indexed_repo) -> None:
    assert "symbols.ndjson" not in _ctx(m._handler(_payload(indexed_repo, pattern="def _alpha_beta")))
    sidx = indexed_repo / ".structural-index"
    sidx.mkdir()
    (sidx / "symbols.ndjson").write_text("{}\n", encoding="utf-8")
    assert ".structural-index/symbols.ndjson" in _ctx(m._handler(_payload(indexed_repo, pattern="def _gamma_delta")))


def test_slow_phase_names_the_leg_that_spent_the_time(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from coordinator_core.telemetry import op_row_fields

    def _slow(_params) -> str:
        time.sleep(0.08)
        return ""

    monkeypatch.setattr(m.em_turn_count, "record_launch", _slow)
    token = op_row_fields.begin()
    m._handler(_payload(indexed_repo, pattern="some text"))
    fields = op_row_fields.drain(token)
    assert fields["slow_phase"] == "launch_record"
    assert fields["spans"][0]["wall_ms"] >= 60


def test_hook_deadline_stops_before_the_first_leg(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.hooks import _preuse_phases
    from coordinator_core.telemetry import op_row_fields

    monkeypatch.setattr(_preuse_phases, "_door_deadline_s", lambda: 0.5)
    called = []
    monkeypatch.setattr(m.em_turn_count, "record_launch", lambda p: called.append(1))
    token = op_row_fields.begin()
    out = m._handler(_payload(indexed_repo, pattern="some text"))
    assert "guards did not finish; allowed, not evaluated." in out["systemMessage"]
    assert "permissionDecision" not in out["hookSpecificOutput"]
    fields = op_row_fields.drain(token)
    assert fields["deadline_stop"] == "grep_tool_scope"
    assert not called


def test_subagent_read_skips_the_launch_record(indexed_repo, recorded):
    payload = _payload(indexed_repo, tool="Read", agent_id="a1b2")
    assert m._handler(payload) == m.no_advisory()
    assert recorded == []


def _count(repo, sid, suffix: str = "") -> int:
    from pathlib import Path

    from coordinator_core.hooks.support.git_common_dir import resolve_git_common_dir
    from coordinator_core.session_hub_path import session_dir_for

    d = session_dir_for(Path(resolve_git_common_dir(str(repo))), sid)
    f = d / (m._GREP_AFTER_NUDGE_COUNT + suffix)
    return int(f.read_text()) if f.exists() else 0


def test_grep_after_nudge_is_counted_never_denied(indexed_repo) -> None:
    sid = str(uuid.uuid4())
    other = str(uuid.uuid4())
    assert _count(indexed_repo, sid) == 0
    first = m._handler(_payload(indexed_repo, pattern="some text", session_id=sid))
    assert "this repo has a code index" in _ctx(first)
    assert _count(indexed_repo, sid) == 0
    for _ in range(2):
        env = m._handler(_payload(indexed_repo, pattern="more text", session_id=sid))
        assert _ctx(env) == ""
        assert "deny" not in str(env).lower()
    assert _count(indexed_repo, sid) == 2
    m._handler(_payload(indexed_repo, pattern="x", session_id=other))
    assert _count(indexed_repo, other) == 0
    m._handler(_payload(indexed_repo, tool="Glob", pattern="*.py", session_id=sid))
    assert _count(indexed_repo, sid) == 2


def test_grep_count_write_failure_fails_open(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    sid = str(uuid.uuid4())
    m._handler(_payload(indexed_repo, pattern="a", session_id=sid))
    monkeypatch.setattr(m.Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert _ctx(m._handler(_payload(indexed_repo, pattern="b", session_id=sid))) == ""


_IO_EVENTS: list = []
_IO_RECORDING = [False]


def _record_io(event: str, args: tuple) -> None:
    if _IO_RECORDING[0] and event in ("open", "os.listdir", "os.scandir"):
        _IO_EVENTS.append((event, str(args[0])))


# An audit hook cannot be removed: one registration per process, gated on _IO_RECORDING.
sys.addaudithook(_record_io)


#: Steady Grep: the after-nudge counter's read and write; nothing proportional to the corpus.
_STEADY_IO_BOUND = 4
_CPU_BAR_MS = 50.0


def test_a_steady_grep_is_under_the_cpu_bar_with_bounded_file_io(indexed_repo) -> None:
    import time

    sid = str(uuid.uuid4())
    for pat in ("warm", "warm2"):
        m._handler(_payload(indexed_repo, pattern=pat, session_id=sid))
    calls = 5
    _IO_EVENTS.clear()
    _IO_RECORDING[0] = True
    t0 = time.process_time()
    try:
        for i in range(calls):
            m._handler(_payload(indexed_repo, pattern=f"steady {i}", session_id=sid))
    finally:
        _IO_RECORDING[0] = False
    cpu_ms = (time.process_time() - t0) * 1000.0 / calls
    assert cpu_ms < _CPU_BAR_MS
    assert len(_IO_EVENTS) / calls <= _STEADY_IO_BOUND, _IO_EVENTS


def test_a_steady_grep_io_does_not_grow_with_the_session_dir(indexed_repo) -> None:
    """A per-call read of the whole session dir would scale with its sentinel count."""
    sid = str(uuid.uuid4())
    m._handler(_payload(indexed_repo, pattern="warm", session_id=sid))
    from coordinator_core.hooks.support.git_common_dir import resolve_git_common_dir
    from coordinator_core.session_hub_path import session_dir_for

    d = session_dir_for(Path(resolve_git_common_dir(str(indexed_repo))), sid)
    for i in range(200):
        (d / f"unrelated-sentinel-{i}").touch()
    _IO_EVENTS.clear()
    _IO_RECORDING[0] = True
    try:
        m._handler(_payload(indexed_repo, pattern="after", session_id=sid))
    finally:
        _IO_RECORDING[0] = False
    assert not any(e == "os.listdir" or e == "os.scandir" for e, _ in _IO_EVENTS), _IO_EVENTS
    assert len(_IO_EVENTS) <= _STEADY_IO_BOUND, _IO_EVENTS


_SCOPE_DENY = (
    "[guard] DENY-GREP-TOOL-SCOPE: non-scoped Grep target ({cls}) is denied. Instead: code-index symbol or semantic search, "
    "or a scoped file or subpath; a file-type glob does not count."
)


def _scope_reason(out: dict) -> str:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecisionReason") or ""


def test_grep_scope_denies_each_non_scoped_target_with_production_text(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    home = indexed_repo.parent / "home-dir"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cases = [
        (str(home), "large"),
        ("/", "drive_root"),
        (str(indexed_repo), "repo_root"),
        (str(indexed_repo.parent), "ancestor"),
    ]
    for target, cls in cases:
        out = m._handler(_payload(indexed_repo, pattern="foo", path=target))
        assert _scope_reason(out) == _SCOPE_DENY.format(cls=cls), target
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_grep_scope_without_a_path_judges_the_cwd(indexed_repo) -> None:
    out = m._handler(_payload(indexed_repo, pattern="foo", path=None))
    assert _scope_reason(out) == _SCOPE_DENY.format(cls="repo_root")


def test_grep_scope_runs_before_the_session_id_checks(indexed_repo) -> None:
    payload = _payload(indexed_repo, pattern="foo", path=str(indexed_repo))
    payload["session_id"] = ""
    assert _scope_reason(m._handler(payload)) == _SCOPE_DENY.format(cls="repo_root")


def test_grep_scope_is_silent_for_a_scoped_subpath(indexed_repo) -> None:
    out = m._handler(_payload(indexed_repo, pattern="foo", path=str(indexed_repo / "pkg")))
    assert _scope_reason(out) == ""
    assert "permissionDecision" not in (out.get("hookSpecificOutput") or {})


@pytest.mark.parametrize("tool", ["Read", "Glob"])
def test_grep_scope_is_silent_for_read_and_glob(indexed_repo, tool) -> None:
    out = m._handler(_payload(indexed_repo, tool=tool, pattern="foo", path=str(indexed_repo)))
    assert "permissionDecision" not in (out.get("hookSpecificOutput") or {})


def test_grep_scope_failure_fails_open(indexed_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(params):
        raise RuntimeError("x")

    monkeypatch.setattr(m.guard_grep_tool_scope, "evaluate", _boom)
    out = m._handler(_payload(indexed_repo, pattern="foo", path=str(indexed_repo)))
    assert "permissionDecision" not in (out.get("hookSpecificOutput") or {})


def test_grep_scope_advisory_envelope_is_returned_verbatim_and_skips_later_legs(
    indexed_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.hooks import guard_grep_tool_scope as scope

    advisory = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "scope advisory"}}
    monkeypatch.setattr(scope, "apply_guard_level", lambda *a, **k: advisory)

    def _later_leg(params):
        raise AssertionError("later leg ran after the grep scope envelope")

    monkeypatch.setattr(m.em_turn_count, "record_launch", _later_leg)
    out = m._handler(_payload(indexed_repo, pattern="foo", path=str(indexed_repo), agent_id="sub1"))
    assert out == advisory
