"""Pins the terse_reply contract: budget, composition, verdict flag, guard and invite wording."""

from coordinator_core.subagent_sandbox import terse_reply as tr


def test_over_budget_boundary():
    assert not tr.is_over_budget("x" * tr.TERSE_REPLY_MAX_CHARS)
    assert tr.is_over_budget("x" * (tr.TERSE_REPLY_MAX_CHARS + 1))


def test_compose_without_flag():
    out = tr.compose_terse_reply("DONE: C0", "a/b.md", False)
    assert out.splitlines() == ["DONE: C0", "sidecar: a/b.md"]


def test_compose_with_blank_flag_and_single_line_status():
    out = tr.compose_terse_reply("DONE:\nC0", "a/b.md", True)
    assert out.splitlines() == ["DONE: C0", "sidecar: a/b.md", "sidecar verdict: blank"]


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
