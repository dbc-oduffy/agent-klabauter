"""hooks.session_start_group_em_autoenter enters Group EM standing only for a PM start in the group-em home."""

import pytest

from coordinator_core.hooks import session_start_group_em_autoenter as hook

SID = "sid-1"
HOME_CWD = "group-em-home"
CLAIMED = {
    "standing": {"claimed": True, "message": "claimed by sid-1"},
    "roster": [{"session_id": "p1", "state": "IDLE", "reason": "r", "candidate": True}],
    "roster_considered": 3,
    "digest": {"entries": [], "suppressed": []},
}


@pytest.fixture
def home(monkeypatch):
    calls = {"autolink": 0, "enter": []}
    monkeypatch.setattr(hook.gem_home, "is_home", lambda cwd: True)
    monkeypatch.setattr(hook.gem_home, "gem_holder", lambda: None)
    monkeypatch.setattr(hook, "_spawn_autolink", lambda: calls.__setitem__("autolink", calls["autolink"] + 1))
    monkeypatch.setattr(hook, "_box_blocks", lambda *a, **k: ["BOX BLOCK"])
    monkeypatch.setattr(
        hook, "_enter", lambda cwd, sid: calls["enter"].append((cwd, sid)) or (0, CLAIMED, "")
    )
    return calls


def _payload(source="startup", **extra):
    return {"source": source, "session_id": SID, "cwd": HOME_CWD, **extra}


def _context(result):
    return result["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    ("source", "holder", "expected"),
    [
        ("startup", None, True),
        ("resume", {"session_id": SID}, True),
        ("clear", {"session_id": SID}, True),
        ("compact", {"session_id": SID}, True),
        ("resume", {"session_id": "other"}, False),
        ("compact", None, False),
        ("fork", {"session_id": SID}, False),
    ],
)
def test_should_enter_matrix(source, holder, expected):
    assert hook.should_enter(source, SID, holder) is expected


def test_startup_in_home_enters_and_renders_the_active_context(home):
    result = hook._handler({"payload": _payload()})
    text = _context(result)
    assert home["enter"] == [(HOME_CWD, SID)] and home["autolink"] == 1
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "Group EM entry ACTIVE" in text and "coordinator-invoke groupem.enter" in text
    assert "BOX BLOCK" in text and "group-em-watch" in text


def test_outside_the_home_nothing_enters(home, monkeypatch):
    monkeypatch.setattr(hook.gem_home, "is_home", lambda cwd: False)
    assert hook._handler({"payload": _payload()}) == {}
    assert home["enter"] == [] and home["autolink"] == 0


def test_reentry_without_the_standing_never_claims(home):
    assert hook._handler({"payload": _payload("resume")}) == {}
    assert home["enter"] == []


def test_reentry_by_the_holder_refreshes(home, monkeypatch):
    monkeypatch.setattr(hook.gem_home, "gem_holder", lambda: {"session_id": SID})
    assert "ACTIVE" in _context(hook._handler({"payload": _payload("resume")}))
    assert len(home["enter"]) == 1


def test_missing_session_or_cwd_is_silent(home):
    assert hook._handler({"payload": {"source": "startup", "cwd": "/x"}}) == {}
    assert hook._handler({"payload": {"source": "startup", "session_id": SID}}) == {}


def test_refusal_renders_not_entered_with_the_by_hand_hint(home, monkeypatch):
    monkeypatch.setattr(hook, "_enter", lambda cwd, sid: (8, {}, "no entry proof"))
    text = _context(hook._handler({"payload": _payload()}))
    assert "NOT ENTERED (human entry unproven)" in text and "no entry proof" in text
    assert text.endswith(hook._TYPE_IT_HINT)


def test_unclaimed_standing_renders_refused_without_the_hint(home, monkeypatch):
    refused = {"standing": {"claimed": False, "message": "taken"}}
    monkeypatch.setattr(hook, "_enter", lambda cwd, sid: (5, refused, ""))
    text = _context(hook._handler({"payload": _payload()}))
    assert "Group EM entry REFUSED" in text and hook._TYPE_IT_HINT not in text


def test_refused_context_carries_the_engine_cause_not_the_bare_default(home, monkeypatch):
    from coordinator_core.ops import group_em_enter as gee

    holder = "99999999-8888-7777-6666-555555555555"
    standing = gee.build_standing({"claimed": False, "holder": holder, "entry_status": "pending"}, SID, None)
    monkeypatch.setattr(hook, "_enter", lambda cwd, sid: (5, {"standing": standing}, ""))
    text = _context(hook._handler({"payload": _payload()}))
    rendered = hook.render_entry_context({"standing": standing}, 5, "")
    cause = standing["message"]
    assert rendered.startswith(f"Group EM entry REFUSED: {cause}")
    assert cause in text and holder in text and "pending" in text
    assert "nomination refused." not in text and "nomination refused." not in rendered


def test_empty_result_with_a_clean_exit_renders_the_error(home, monkeypatch):
    monkeypatch.setattr(hook, "_enter", lambda cwd, sid: (0, {}, ""))
    text = _context(hook._handler({"payload": _payload()}))
    assert "NOT ENTERED (exit code 0)" in text and "groupem.enter returned no result" in text


def test_box_blocks_loads_and_spawns_nothing_for_a_box_specs_script(tmp_path, monkeypatch):
    loaded, spawned = [], []
    real_load = hook._load_bin_module

    def load(bin_dir, filename, name):
        loaded.append(filename)
        return real_load(bin_dir, filename, name)

    monkeypatch.setattr(hook, "_load_bin_module", load)
    monkeypatch.setattr(hook, "_spawn_detached", lambda script: spawned.append(script))
    bin_dir = tmp_path / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "group-em-box-specs.py").write_text("raise RuntimeError('must not load')\n")
    (bin_dir / "group-em-box-specs-refresh.py").write_text("")
    monkeypatch.setattr(hook, "_ENGINE_ROOT", tmp_path)
    blocks = hook._box_blocks("repo", SID, CLAIMED)
    assert "group-em-box-specs.py" not in loaded
    assert spawned == []
    assert all("Box specs" not in b for b in blocks)


def test_active_context_is_a_pointer_not_a_roster_paste():
    roster = [{"session_id": f"p{i}", "state": "IDLE", "reason": "r" * 120} for i in range(40)]
    entered = {**CLAIMED, "roster": roster}
    text = hook.render_entry_context(entered, 0, "")
    assert text.startswith("Group EM entry ACTIVE")
    assert "roster 40/3" in text and "coordinator-invoke groupem.enter" in text
    assert "p9 " not in text and "r" * 20 not in text
    assert len(text.encode("utf-8")) <= 300


def test_enter_maps_engine_failure_to_exit_seven(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(hook, "reentrant_dispatch", boom)
    code, entered, stderr = hook._enter(HOME_CWD, SID)
    assert (code, entered) == (7, {}) and "down" in stderr


def test_enter_maps_an_engine_refusal_to_its_exit_code(monkeypatch):
    refused = {"refusal": "R", "exit_code": 8, "standing": {"claimed": False, "message": "no proof"}}
    monkeypatch.setattr(hook, "reentrant_dispatch", lambda *a, **k: refused)
    assert hook._enter(HOME_CWD, SID) == (8, {}, "no proof")


def test_unknown_exit_renders_the_exit_code_and_stderr_not_the_pm_default(home, monkeypatch):
    monkeypatch.setattr(hook, "_enter", lambda cwd, sid: (3, {}, "engine said boom"))
    text = _context(hook._handler({"payload": _payload()}))
    assert "engine said boom" in text and "3" in text
    assert "PM's call" not in text
