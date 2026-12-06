"""Pins the terse_reply contract: budget, composition, verdict flag, guard and invite wording."""

from coordinator_core.subagent_sandbox import terse_reply as tr


def test_over_budget_boundary():
    assert not tr.is_over_budget("x" * tr.TERSE_REPLY_MAX_CHARS)
    assert tr.is_over_budget("x" * (tr.TERSE_REPLY_MAX_CHARS + 1))


def test_compose_without_flag():
    out = tr.compose_terse_reply("DONE: C0", "a/b.md", False)
    assert out.splitlines() == ["DONE: C0", "Sidecar: a/b.md"]


def test_compose_with_blank_flag_and_single_line_status():
    out = tr.compose_terse_reply("DONE:\nC0", "a/b.md", True)
    assert out.splitlines() == ["DONE: C0", "Sidecar: a/b.md", "sidecar verdict: blank"]


def test_marker_matches_codex_runner_and_round_trips():
    from coordinator_core.codex_runner import output

    assert tr.SIDECAR_MARKER == output.SIDECAR_MARKER == "Sidecar: "
    out = tr.compose_terse_reply("DONE: C0", "a/b.md", False, fields=["gate-blocker: x"])
    assert tr.parse_sidecar_marker(out) == "a/b.md"
    assert tr.parse_sidecar_marker("no marker here") is None
    assert out.splitlines() == ["DONE: C0", "Sidecar: a/b.md", "gate-blocker: x"]


_REPORT = (
    "DONE: C0b\n## Findings\nLong prose.\nMore prose.\n"
    "FAILED coordinator_core/x/test_a.py::test_one - boom\n"
    'revise_items: [{"id": "R2", "status": "met", "evidence": "e"}]\n'
    "gate-blocker: outside-footprint: t\nSidecar: a/b.md\n<exit-status>DONE</exit-status>\n"
)


def test_extract_structured_fields_keeps_fields_drops_prose():
    assert tr.extract_structured_fields(_REPORT) == [
        "FAILED coordinator_core/x/test_a.py::test_one - boom",
        'revise_items: [{"id": "R2", "status": "met", "evidence": "e"}]',
        "gate-blocker: outside-footprint: t",
        "<exit-status>DONE</exit-status>",
    ]
    assert tr.extract_structured_fields("just prose\nand more") == []


def test_needs_shaping_both_sides():
    assert tr.needs_shaping("x" * (tr.TERSE_REPLY_MAX_CHARS + 1))
    assert tr.needs_shaping(_REPORT)
    assert tr.needs_shaping("a\n```\ncode\n```")
    assert tr.needs_shaping("a\nb\nc\nd\ne")
    assert not tr.needs_shaping("DONE: C0\nSidecar: a/b.md\n<exit-status>DONE</exit-status>")
    assert not tr.needs_shaping("DONE: C0")


_FENCED = (
    "DONE: C0b\n```\nSidecar: old/obsolete.md\ngate-blocker: quoted\nFAILED a/test_q.py::t\n```\n"
    "gate-blocker: real\nSidecar: new/real.md\n"
)
_TILDE = "DONE\n~~~\ngate-blocker: quoted\n~~~\nSidecar: p.md\n"


def test_fenced_fields_and_pointer_stay_in_the_report():
    assert tr.extract_structured_fields(_FENCED) == ["gate-blocker: real"]
    assert tr.parse_sidecar_marker(_FENCED) == "new/real.md"
    assert tr.extract_structured_fields(_TILDE) == []
    assert tr.parse_sidecar_marker("```\nSidecar: x.md\n```\n") is None


def test_unfenced_fields_and_pointer_survive():
    assert tr.extract_structured_fields("DONE\ngate-blocker: real\n") == ["gate-blocker: real"]
    assert tr.parse_sidecar_marker("DONE\nSidecar: p.md\n") == "p.md"


def test_fence_kinds_do_not_cross_close():
    text = "~~~\n```\ngate-blocker: inside\n~~~\ngate-blocker: outside\n"
    assert tr.extract_structured_fields(text) == ["gate-blocker: outside"]
    assert tr.extract_structured_fields("```\ngate-blocker: unclosed\n") == []


def test_fence_closes_only_on_same_char_and_at_least_the_opening_length():
    short_close = "````\ngate-blocker: inside\n```\ngate-blocker: still inside\n"
    assert tr.extract_structured_fields(short_close) == []
    longer_close = "```\ngate-blocker: inside\n`````\ngate-blocker: outside\n"
    assert tr.extract_structured_fields(longer_close) == ["gate-blocker: outside"]
    info_close = "```\nx\n```python\ngate-blocker: still inside\n"
    assert tr.extract_structured_fields(info_close) == []


def test_last_outside_pointer_wins():
    assert tr.parse_sidecar_marker("Sidecar: a.md\n```\nSidecar: b.md\n```\nSidecar: c.md\n") == "c.md"


def test_both_fence_kinds_trigger_inline_body():
    assert tr.needs_shaping("a\n~~~\ncode\n~~~")
    assert tr.needs_shaping("a\n```\ncode\n```")
    assert not tr.needs_shaping("DONE: C0\nSidecar: a/b.md")


def test_select_status_line_skips_fences_headings_and_markers():
    assert tr.select_status_line("```\nfenced prose\n```\nDONE: C0b\n") == "DONE: C0b"
    assert tr.select_status_line("~~~\nfenced\n~~~\n## H\nSidecar: p.md\nDONE: ok\n") == "DONE: ok"
    assert tr.select_status_line("Sidecar: old.md\ngate-blocker: g\n") == "Done."
    assert tr.select_status_line("x" * 300) == "x" * 160


def test_shaping_switch_defaults_off():
    assert tr.SHAPING_ENABLED is False


def test_advisory_text_names_the_sidecar_path():
    assert ".coordinator-local/x.md" in tr.ADVISORY_TEXT.format(sidecar_path=".coordinator-local/x.md")


def test_advisory_text_carries_welcoming_wording():
    msg = tr.ADVISORY_TEXT.format(sidecar_path="p.md")
    assert "opinions and feedback" in msg
    assert "easy to share and act on" in msg
    assert "sidecar" in msg
    assert "sorry" not in msg.lower()


def test_verdict_blank_cases(tmp_path):
    missing = tmp_path / "nope.md"
    assert tr.sidecar_verdict_blank(missing)
    empty = tmp_path / "e.md"
    empty.write_text("---\nverdict:\n---\n## Verdict\n<!-- fill -->\n\n## Next\n", encoding="utf-8")
    assert tr.sidecar_verdict_blank(empty)
    absent = tmp_path / "a.md"
    absent.write_text("---\nstatus: open\n---\nbody\n", encoding="utf-8")
    assert tr.sidecar_verdict_blank(absent)


def test_verdict_filled_cases(tmp_path):
    fm = tmp_path / "f.md"
    fm.write_text("---\nverdict: pass\n---\n", encoding="utf-8")
    assert not tr.sidecar_verdict_blank(fm)
    sec = tmp_path / "s.md"
    sec.write_text("## Verdict\n\nShip it.\n\n## Next\n", encoding="utf-8")
    assert not tr.sidecar_verdict_blank(sec)


def test_shortening_guard_text_wording():
    msg = tr.SHORTENING_GUARD_TEXT.format(sidecar_path=".coordinator-local/x.md")
    assert "shortened" in msg
    assert ".coordinator-local/x.md" in msg
    assert "opinions and feedback" in msg
    assert "easy to share and act on" in msg
    assert "sorry" not in msg.lower()


def test_sidecar_invite_text_wording():
    assert "whatever you want to say" in tr.SIDECAR_INVITE_TEXT
    assert "sidecar" in tr.SIDECAR_INVITE_TEXT
    assert "opinions and feedback" in tr.SIDECAR_INVITE_TEXT
    assert "easy to share and act on" in tr.SIDECAR_INVITE_TEXT
    assert "optional" not in tr.SIDECAR_INVITE_TEXT.lower()
