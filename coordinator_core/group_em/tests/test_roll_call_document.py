import pytest

from coordinator_core.group_em import roll_call, roll_call_document as doc

ID = "rc-doc-1"
T0 = 1_800_000_000.0


def _goal(**over):
    goal = {
        "goal_id": "g1", "target": "p95 < 200ms", "measured_now": "310ms", "gap": "110ms",
        "next_lever": "cache roster", "expected_gain": "-90ms", "owner": "alpha",
        "eta": "2026-12-01",
    }
    goal.update(over)
    return goal


def _report(**over):
    report = {
        "goal": "ship doc", "slice_evidence": "PR 12 | merged", "remaining_distance": "one leg",
        "next_action": "land", "blocker_owner": "beta", "pause_changed": "no",
    }
    report.update(over)
    return report


@pytest.fixture
def home(tmp_path):
    addressees = {
        "local": [
            {"session_id": "zzzz-9", "name": "zulu", "kind": "claude"},
            {"session_id": "aaaa-1", "name": "alpha", "kind": "claude"},
        ],
        "far": [{"key": "boxB:bbbb-2", "box_id": "boxB", "name": "beta"}],
        "excluded": [],
    }
    roll_call.open_roll_call_once(ID, addressees, "ask", deadline_minutes=10, now=T0, home=tmp_path)
    up = dict(home=tmp_path, priority_goal_id="g1")
    roll_call.upsert_reply(ID, "aaaa-1", [_goal()], now=T0 + 60, **up)
    roll_call.upsert_reply(
        ID, "aaaa-1", None, now=T0 + 90, phase="scout", report=_report(), home=tmp_path
    )
    roll_call.upsert_reply(ID, "boxB:bbbb-2", [_goal(goal_id="g1", owner="beta")], now=T0 + 3600, **up)
    return tmp_path


def _render(home):
    return doc.render(roll_call.load_record(ID, home), roll_call.status(ID, home))


def test_render_is_byte_identical_across_calls(home):
    assert _render(home) == _render(home)


def test_sections_sorted_by_key_with_both_phase_subsections(home):
    text = _render(home)
    names = [line for line in text.splitlines() if line.startswith("## ")]
    assert names == ["## alpha", "## beta", "## zulu"]
    alpha = text.split("## alpha")[1].split("## beta")[0]
    assert "### Check-in" in alpha and "### Scout" in alpha
    assert "target: p95 < 200ms" in alpha
    assert "slice_evidence: PR 12 | merged" in alpha
    assert "Created: 2027-01-15T08:00:00Z" in text


def test_missing_and_late_listed_per_phase(home):
    text = _render(home)
    checkin = text.split("### Check-in coverage")[1].split("### Scout coverage")[0]
    scout = text.split("### Scout coverage")[1].split("## alpha")[0]
    assert "| zulu | missing |" in checkin
    assert "| boxB:bbbb-2 | late |" in checkin
    assert "| zulu | missing |" in scout and "| beta | missing |" in scout
    assert "| boxB:bbbb-2 | late |" not in scout
    zulu = text.split("## zulu")[1]
    assert zulu.count("No reply received.") == 2


def test_empty_phase_table_says_none(tmp_path):
    roll_call.open_roll_call_once("rc-e", {"local": [], "far": [], "excluded": []}, "x", now=T0, home=tmp_path)
    text = doc.render(roll_call.load_record("rc-e", tmp_path), roll_call.status("rc-e", tmp_path))
    assert text.count("| - | none missing or late |") == 2


def test_write_document_path_and_bytes_stable(home):
    first = doc.write_document(ID, home)
    assert first == home / "roll-call" / f"{ID}.md"
    body = first.read_bytes()
    assert doc.write_document(ID, home) == first and first.read_bytes() == body
    assert b"\r" not in body and body == _render(home).encode("utf-8")


def test_write_rewrite_brief_names_agent_and_document(home):
    path = doc.write_rewrite_brief(ID, home)
    assert path == home / "roll-call" / f"{ID}.exec-brief.md"
    text = path.read_text(encoding="utf-8")
    assert "coordinator:lean-reader" in text
    assert str(home / "roll-call" / f"{ID}.md") in text
    assert "Do not write" in text


def test_store_exec_rewrite_writes_exec_md(home):
    path = doc.store_exec_rewrite(ID, "summary", home)
    assert path == home / "roll-call" / f"{ID}.exec.md"
    assert path.read_text(encoding="utf-8") == "summary\n"


def test_unknown_and_unsafe_ids_refused_nothing_written(tmp_path):
    for fn in (doc.write_document, doc.write_rewrite_brief):
        with pytest.raises(ValueError):
            fn("rc-nope", tmp_path)
    with pytest.raises(ValueError):
        doc.store_exec_rewrite("rc-nope", "x", tmp_path)
    with pytest.raises(ValueError):
        doc.write_document("../escape", tmp_path)
    assert not (tmp_path / "roll-call").exists()


def test_v1_record_reply_renders_as_checkin(tmp_path):
    roll_call.open_roll_call_once(
        "rc-v1", {"local": [{"session_id": "a-1", "name": "alpha", "kind": "claude"}], "far": [], "excluded": []},
        "x", now=T0, home=tmp_path,
    )
    path = roll_call.record_path("rc-v1", tmp_path)
    record = roll_call.load_record("rc-v1", tmp_path)
    record["replies"] = {"a-1": {"goals": [_goal()], "received_at": T0 + 1, "late": False}}
    doc.roll_call.atomic_record.write_json_atomic(path, record)
    text = doc.render(roll_call.load_record("rc-v1", tmp_path), roll_call.status("rc-v1", tmp_path))
    alpha = text.split("## alpha")[1]
    assert "target: p95 < 200ms" in alpha.split("### Scout")[0]
    assert "No reply received." in alpha.split("### Scout")[1]
