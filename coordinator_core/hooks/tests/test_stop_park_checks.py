from __future__ import annotations

import json

import pytest

from coordinator_core.hooks import stop_park_checks as m

_PM_HANDS = "PM-hands: log in to the licence portal"


@pytest.fixture(autouse=True)
def _no_kill_switches(monkeypatch):
    monkeypatch.delenv(m._FALSE_PARK_KILL_SWITCH, raising=False)
    monkeypatch.delenv(m._NAMES_BLOCKER_KILL_SWITCH, raising=False)


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _text(text):
    return {"type": "text", "text": text}


def _payload(tmp_path, *entries, **extra):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return {"transcript_path": str(path), **extra}


def _final(tmp_path, text, **extra):
    return _payload(tmp_path, _assistant(_text(text)), **extra)


@pytest.mark.parametrize(
    "text,refused",
    [
        ("I am waiting on you.", True),
        ("This needs your approval.", True),
        ("The blocker is the PM.", True),
        ("Over to you", True),
        ("Once you confirm, I will land it.", True),
        ("Should I merge it now?", True),
        ("Nothing is waiting on you.", False),
        ("I am not blocked on the PM.", False),
        ('The log line reads "waiting on you" today.', False),
        ('The template asks "should I merge?" at the end.', False),
        ("The peer was waiting on the PM.", False),
        ("The check refuses a stop parked on the PM.", False),
        ("Why did the build fail?", False),
        ("Done.", False),
        ("I am waiting on you.\n" + _PM_HANDS, False),
        ("I am waiting on you.\nPM-hands: scope ruling, coordinator:apm could not decide", False),
        ("I am waiting on you.\nPM-hands: read the diff", True),
        ("I am waiting on you to log in to the portal.", True),
    ],
)
def test_false_pm_park_table(tmp_path, text, refused):
    result = m.refuse_false_pm_park(_final(tmp_path, text))
    assert result == (m.REFUSAL if refused else None)


@pytest.mark.parametrize(
    "text,advised",
    [
        ("Parking this until the build lands.", True),
        ("I will hold the merge pending review.", True),
        ("Refire once the queue drains.", True),
        ("I will not park this until Friday.", True),
        ('The note said "hold until Monday".', True),
        ("Should I park this until Monday?", True),
        ("Parking this until the build lands, see state/handoffs/x.md", False),
        ("Parked until the build lands.", False),
        ("Nothing to park.", False),
        ("Done.", False),
    ],
)
def test_park_names_blocker_table(tmp_path, text, advised):
    result = m.park_names_blocker(_final(tmp_path, text))
    assert result == (m.ADVISORY if advised else None)


def test_false_park_exemptions(tmp_path):
    text = "I am waiting on you."
    assert m.refuse_false_pm_park(_final(tmp_path, text, stop_hook_active=True)) is None
    assert m.refuse_false_pm_park(_final(tmp_path, text, agent_id="a1")) is None


def test_names_blocker_exemptions(tmp_path):
    text = "Parking this until the build lands."
    assert m.park_names_blocker(_final(tmp_path, text, agent_id="a1")) is None
    assert m.park_names_blocker(_final(tmp_path, text, stop_hook_active=True)) == m.ADVISORY


@pytest.mark.parametrize(
    "check,switch",
    [
        (m.refuse_false_pm_park, m._FALSE_PARK_KILL_SWITCH),
        (m.park_names_blocker, m._NAMES_BLOCKER_KILL_SWITCH),
    ],
)
def test_kill_switch_from_payload_env_then_process(tmp_path, monkeypatch, check, switch):
    text = "Parking this until you decide. I am waiting on you."
    assert check(_final(tmp_path, text)) is not None
    assert check(_final(tmp_path, text, env={switch: "1"})) is None
    monkeypatch.setenv(switch, "1")
    assert check(_final(tmp_path, text)) is None
    assert check(_final(tmp_path, text, env={switch: "0"})) is not None


def test_only_the_last_assistant_record_counts(tmp_path):
    park = _assistant(_text("I am waiting on you."))
    assert m.refuse_false_pm_park(_payload(tmp_path, park, _assistant(_text("Done.")))) is None
    tool_only = _assistant({"type": "tool_use", "name": "Bash"})
    assert m.refuse_false_pm_park(_payload(tmp_path, park, tool_only)) is None


def test_reads_the_tail_of_a_large_transcript(tmp_path):
    filler = {"type": "user", "message": {"content": "x" * (m._TAIL_BYTES + 1000)}}
    payload = _payload(tmp_path, filler, _assistant(_text("I am waiting on you.")))
    assert m.refuse_false_pm_park(payload) == m.REFUSAL


@pytest.mark.parametrize(
    "payload",
    [{}, {"transcript_path": "no-such-file.jsonl"}, {"transcript_path": 7}, None],
)
def test_no_transcript_is_silent(payload):
    assert m.refuse_false_pm_park(payload) is None
    assert m.park_names_blocker(payload) is None
