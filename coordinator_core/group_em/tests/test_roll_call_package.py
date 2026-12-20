import importlib.util
import json
from pathlib import Path

import pytest

from coordinator_core.group_em import roll_call, roll_call_document, roll_call_package as pkg

ID = "rc-pkg-1"
T0 = 1_800_000_000.0
REPO = Path(__file__).resolve().parents[3]
DESIGN = REPO / "docs" / "design" / "roll-call-output"
DS = pkg.CSS_DIR
needs_design = pytest.mark.skipif(not DESIGN.is_dir(), reason="the design folder is not published")
ORDER = ["Asks for the PM", "Achievements", "Good news", "Bad news", "Blockers", "Progress", "What is next"]


def _goal(**over):
    goal = {
        "goal_id": "g1", "target": "p95 < 200ms", "measured_now": "310ms", "gap": "110ms",
        "next_lever": "cache roster", "expected_gain": "-90ms", "owner": "alpha", "eta": "2026-12-01",
    }
    goal.update(over)
    return goal


def _report(**over):
    report = {
        "goal": "ship doc", "slice_evidence": "PR 12 merged", "remaining_distance": "one leg",
        "next_action": "land it", "blocker_owner": "beta", "pause_changed": "no",
    }
    report.update(over)
    return report


@pytest.fixture
def home(tmp_path):
    addressees = {
        "local": [{"session_id": "aaaa-1", "name": "alpha", "kind": "claude"},
                  {"session_id": "zzzz-9", "name": "zulu<b>", "kind": "claude"}],
        "far": [{"key": "boxB:bbbb-2", "box_id": "boxB", "name": "beta"}],
        "excluded": [],
    }
    roll_call.open_roll_call_once(ID, addressees, "ask", deadline_minutes=10, now=T0, home=tmp_path)
    up = dict(home=tmp_path, priority_goal_id="g1")
    roll_call.upsert_reply(ID, "aaaa-1", [_goal()], now=T0 + 60, **up)
    roll_call.upsert_reply(ID, "aaaa-1", None, now=T0 + 90, phase="scout", report=_report(), home=tmp_path)
    roll_call.upsert_reply(ID, "boxB:bbbb-2", [_goal(owner="beta", blocked_on={"what": "stamp", "owner": "gamma", "date": "2026-12-05"})], now=T0 + 70, **up)
    roll_call.upsert_reply(ID, "zzzz-9", [_goal(owner="zulu")], now=T0 + 80, **up)
    roll_call.upsert_reply(ID, "zzzz-9", None, now=T0 + 95, phase="scout", report=_report(), home=tmp_path)
    roll_call.record_deliveries(ID, {"aaaa-1": {"ok": True}, "boxB:bbbb-2": {"ok": False, "reason": "box_unreachable"}}, now=T0 + 5, home=tmp_path)
    return tmp_path


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_package_files_and_section_order(home):
    index = pkg.build_package(ID, home)
    assert index == home / "roll-call" / ID / "index.html"
    text = index.read_text(encoding="utf-8")
    positions = [text.index(f'aria-label="{name}"') for name in ORDER]
    assert positions == sorted(positions)
    assert text.index("Fleet standup") < text.index(f'aria-label="{ORDER[0]}"')
    assert text.index("<footer") > positions[-1]
    assert "source/record.json" in text.split("<footer")[1]
    assert 'href="ds/cockpit/theme.css"' in text and 'href="ds/cockpit/components/bundle.css"' in text
    assert "support.js" not in text and "<x-dc>" not in text


def test_masthead_counts_and_missing_em_named_per_phase(home):
    text = pkg.build_package(ID, home).read_text(encoding="utf-8")
    head = text.split("</header>")[0]
    assert ">3 / 3</span><span class=\"ox-eyebrow\">check-in replies" in head
    assert ">2 / 3</span><span class=\"ox-eyebrow\">scout replies" in head
    assert "Missing: " in head
    assert "beta</span> on boxB, no scout reply by" in head
    assert "beta</span> on boxB, no check-in reply" not in head


def test_the_stylesheets_ship_inside_the_engine_package():
    package = Path(pkg.__file__).resolve().parents[1]
    assert pkg.CSS_DIR.is_relative_to(package)
    assert all((pkg.CSS_DIR / rel).is_file() for rel in pkg.CSS_FILES)


@needs_design
def test_the_shipped_stylesheets_match_the_design_copies():
    for rel in pkg.CSS_FILES:
        assert (pkg.CSS_DIR / rel).read_bytes() == (DESIGN / "project" / "ds" / "cockpit" / rel).read_bytes()


def test_css_copied_byte_identical_and_source_retained(home):
    out = pkg.build_package(ID, home).parent
    assert (out / "ds/cockpit/theme.css").read_bytes() == (DS / "theme.css").read_bytes()
    assert (out / "ds/cockpit/components/bundle.css").read_bytes() == (DS / "components/bundle.css").read_bytes()
    assert json.loads((out / "source/record.json").read_text()) == roll_call.load_record(ID, home)
    receipts = json.loads((out / "source/receipts.json").read_text())
    legs = {leg["key"]: leg for leg in receipts["legs"]}
    assert set(legs) == {"aaaa-1", "zzzz-9", "boxB:bbbb-2"}
    assert legs["aaaa-1"]["delivery"]["state"] == "confirmed"
    assert legs["boxB:bbbb-2"]["delivery"]["reason"] == "box_unreachable"
    assert legs["zzzz-9"]["delivery"] == {"state": "unsent"}


def test_two_builds_are_byte_identical(home):
    out = pkg.build_package(ID, home).parent
    first = _tree(out)
    pkg.build_package(ID, home)
    assert _tree(out) == first


def test_html_is_escaped(home):
    text = pkg.build_package(ID, home).read_text(encoding="utf-8")
    assert "zulu<b>" not in text and "zulu&lt;b&gt;" in text


def test_exec_rewrite_sections_replace_deterministic_ones(home):
    roll_call_document.write_document(ID, home)
    deterministic = pkg.build_package(ID, home).read_text(encoding="utf-8")
    assert "deterministically" in deterministic
    roll_call_document.store_exec_rewrite(
        ID,
        "# Stamp file blocks the fleet\n\nOne blocker; beta missed scout.\n\n"
        "## Asks for the PM\n- Pick a scoring owner | alpha on local | why it waits\n\n"
        "## Achievements\n- Installer fixtures pass — alpha on local\n\n"
        "## Progress\n- Publish line | alpha | 0.5 | 1 of 2 | run 1\n- Scoring | zulu | | unmeasured |\n\n"
        "## What's next\n- Land the doc (zulu on local)\n",
        home,
    )
    text = pkg.build_package(ID, home).read_text(encoding="utf-8")
    assert "Stamp file blocks the fleet" in text and "One blocker; beta missed scout." in text
    assert "Pick a scoring owner" in text and "Installer fixtures pass" in text
    assert "50 percent" in text and "Land the doc" in text
    assert "beta</span> on boxB, no scout reply by" in text
    assert "Written for the PM by a read-only subagent" in text
    out = pkg.package_dir(ID, home)
    assert (out / "source" / f"{ID}.exec.md").is_file() and (out / "source" / f"{ID}.md").is_file()


def test_exec_without_a_section_falls_back_to_the_record(home):
    roll_call_document.store_exec_rewrite(ID, "# Only a headline\n", home)
    text = pkg.build_package(ID, home).read_text(encoding="utf-8")
    assert "Only a headline" in text
    assert "Unblocked by" in text and "gamma" in text


def test_unknown_id_refused_and_writes_nothing(tmp_path):
    with pytest.raises(ValueError):
        pkg.build_package("rc-none", tmp_path)
    assert not (tmp_path / "roll-call" / "rc-none").exists()


def test_missing_stylesheet_is_refused(home, tmp_path):
    with pytest.raises(FileNotFoundError):
        pkg.build_package(ID, home, ds_dir=tmp_path / "no-ds")


def _gen_brief():
    spec = importlib.util.spec_from_file_location("gen_brief_under_test", DESIGN / "gen_brief.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@needs_design
def test_gen_brief_renders_the_committed_artboards_through_render_brief(tmp_path):
    gen = _gen_brief()
    gen.OUT = tmp_path
    gen.page(1280, "Main.dc.html", "Fleet standup brief")
    gen.page(390, "Mobile.dc.html", "Fleet standup brief, phone")
    assert (tmp_path / "Main.dc.html").read_text() == pkg.render_brief(gen.SAMPLE, 1280, "Fleet standup brief", canvas=True)
    assert (tmp_path / "Main.dc.html").read_bytes() == (DESIGN / "project" / "Main.dc.html").read_bytes()
    assert (tmp_path / "Mobile.dc.html").read_bytes() == (DESIGN / "project" / "Mobile.dc.html").read_bytes()


@needs_design
def test_render_brief_plain_mode_differs_from_canvas_only_in_wrapper():
    model = _gen_brief().SAMPLE
    plain = pkg.render_brief(model)
    assert "x-dc" not in plain and "support.js" not in plain
    assert "x-dc" in pkg.render_brief(model, canvas=True)


def test_d6_alias_reply_attributes_to_the_session_and_masthead_counts_per_box(tmp_path):
    addressees = {
        "local": [{"session_id": "aaaa-1", "name": "alpha", "unimatrix_address": "alpha"}],
        "far": [
            {"key": "uni-mini:sid-2", "box_id": "uni-mini", "name": "mini-em", "session_id": "sid-2",
             "unimatrix_address": "mini-em.uni-mini"},
            {"key": "uni-gipsy:sid-3", "box_id": "uni-gipsy", "name": "gipsy-em", "session_id": "sid-3"},
        ],
        "excluded": [],
    }
    roll_call.open_roll_call_once("rc-d6", addressees, "ask", deadline_minutes=10, now=T0, home=tmp_path)
    roll_call.upsert_reply("rc-d6", "mini-em.uni-mini", [_goal(owner="mini")], now=T0 + 60, home=tmp_path, priority_goal_id="g1")
    record = roll_call.load_record("rc-d6", tmp_path)
    by_id, rows = pkg._directory(record)
    assert by_id["mini-em.uni-mini"] == by_id["sid-2"] == by_id["uni-mini:sid-2"] == ("mini-em", "uni-mini")
    model = pkg.deterministic_model(record, roll_call.status("rc-d6", tmp_path))
    assert ("1 / 1", "check-in replies on uni-mini") in model["coverage"]
    assert ("0 / 1", "check-in replies on uni-gipsy") in model["coverage"]
    assert ("0 / 1", "check-in replies on local") in model["coverage"]
