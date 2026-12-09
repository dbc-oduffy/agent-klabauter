"""Tests for bug_blitz.evidence: target resolution and the closed failing-test grammars."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bug_blitz import evidence
from coordinator_core.bug_blitz.contract import FailingTest, TargetSpec

FIX = Path(__file__).parent / "fixtures" / "evidence"


def test_resolve_backlog(tmp_path):
    assert evidence.resolve_target("backlog", tmp_path) == TargetSpec(kind="backlog")


@pytest.mark.parametrize("spelling", ["state/bug-backlog", "state/bug-backlog/", "./state/bug-backlog", "ABS"])
def test_backlog_dir_spellings_resolve_to_backlog_without_reading(tmp_path, spelling):
    (tmp_path / "state" / "bug-backlog").mkdir(parents=True)
    raw = str((tmp_path / "state" / "bug-backlog").resolve()) if spelling == "ABS" else spelling
    spec = evidence.resolve_target(raw, tmp_path)
    assert spec.kind == "backlog"
    assert evidence.parse_targets(spec).tests == ()


def test_sibling_dir_without_evidence_still_refused(tmp_path):
    (tmp_path / "state" / "bug-backlog-x").mkdir(parents=True)
    spec = evidence.resolve_target("state/bug-backlog-x", tmp_path)
    assert spec.kind == "dir"
    with pytest.raises(evidence.NoFailingTests):
        evidence.parse_targets(spec)


def test_resolve_relative_dir_and_file(tmp_path):
    (tmp_path / "rs").mkdir()
    (tmp_path / "f.txt").write_text("x")
    assert evidence.resolve_target("rs", tmp_path).kind == "dir"
    assert evidence.resolve_target("f.txt", tmp_path).kind == "file"


def test_resolve_relative_nested_file_equals_its_absolute_spelling(tmp_path):
    (tmp_path / "state" / "red-sets").mkdir(parents=True)
    target = tmp_path / "state" / "red-sets" / "x.txt"
    target.write_text("x")
    assert evidence.resolve_target("state/red-sets/x.txt", tmp_path) == evidence.resolve_target(str(target), tmp_path)


def test_resolve_refuses_relative_escape(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "out.txt").write_text("x")
    with pytest.raises(evidence.TargetRefused):
        evidence.resolve_target("../out.txt", repo)


def test_resolve_accepts_existing_absolute_sibling(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    sibling = tmp_path / "sib"
    sibling.mkdir()
    assert evidence.resolve_target(str(sibling), repo).path == str(sibling.resolve())


def test_resolve_refuses_missing_and_empty(tmp_path):
    with pytest.raises(evidence.TargetRefused):
        evidence.resolve_target(str(tmp_path / "nope"), tmp_path)
    with pytest.raises(evidence.TargetRefused):
        evidence.resolve_target("  ", tmp_path)


def test_backlog_parses_empty_without_raising():
    assert evidence.parse_targets(TargetSpec(kind="backlog")).tests == ()


def test_redset_dir_groups_by_file_and_accounts_every_line():
    spec = evidence.resolve_target(str(FIX / "redset"), FIX)
    res = evidence.parse_targets(spec)
    assert len(res.tests) == 5
    grouped = evidence.group_by_file(res.tests)
    assert len(grouped) == 4
    assert len(grouped[("ddct", "test/on-box.test.ts")]) == 2
    assert FailingTest("scripts/lib/parity/player-parity.test.ts", "parity > matches the committed seed", "root") in res.tests


def test_pytest_log():
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(FIX / "pytest.log")))
    assert [(t.file, t.name) for t in res.tests] == [
        ("pkg/tests/test_a.py", "test_one"),
        ("pkg/tests/test_a.py", "TestK::test_two"),
        ("pkg/tests/test_b.py", "test_three"),
    ]
    assert res.tests[0].message == "AssertionError: assert 1 == 2"


def test_vitest_log_with_and_without_package():
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(FIX / "vitest.log")))
    assert [(t.package, t.file) for t in res.tests] == [
        ("ddct", "test/on-box.test.ts"),
        ("", "src/solo.spec.ts"),
    ]


def test_ansi_is_stripped(tmp_path):
    p = tmp_path / "a.log"
    p.write_text("\x1b[31mFAILED\x1b[0m a/test_x.py::test_y\nFAILED a/test_x.py::test_y\n")
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert res.tests == (FailingTest("a/test_x.py", "test_y"),)


def test_pytest_error_summary_lines_are_targets(tmp_path):
    p = tmp_path / "failing-tests.txt"
    p.write_text(
        "FAILED a/test_x.py::test_y - AssertionError: no\n"
        "ERROR a/test_x.py::test_z - fixture 'db' not found\n"
        "ERROR b/test_w.py - ImportError: cannot import name 'q'\n"
        "ERROR b/test_v.py\n"
    )
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert [(t.file, t.name, t.message) for t in res.tests] == [
        ("a/test_x.py", "test_y", "AssertionError: no"),
        ("a/test_x.py", "test_z", "fixture 'db' not found"),
        ("b/test_w.py", "", "ImportError: cannot import name 'q'"),
        ("b/test_v.py", "", ""),
    ]


def test_parametrized_ids_with_spaces_parse_whole(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text(
        "FAILED a/test_x.py::test_y[This is BREADTH] - AssertionError: no\n"
        "a/test_x.py::test_y[two words]\n"
        "FAILED a/test_x.py::test_y[This is BREADTH]\n"
    )
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert [(t.name, t.message) for t in res.tests] == [
        ("test_y[This is BREADTH]", "AssertionError: no"),
        ("test_y[two words]", ""),
        ("test_y[This is BREADTH]", ""),
    ]


def test_bare_node_id_list(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("a/test_x.py::test_y\n\n")
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert res.tests == (FailingTest("a/test_x.py", "test_y"),)
    assert not hasattr(res, "unparsed_count")


@pytest.mark.parametrize("name", ["failing-tests.txt", "ids.txt"])
def test_list_mixing_node_ids_and_bare_path_refuses_naming_each_verbatim(tmp_path, name):
    p = tmp_path / name
    p.write_text("a/test_x.py::test_y\ncoordinator/tests/test_x.py\nnot a test\nb/test_z.py\n")
    with pytest.raises(evidence.UnparsedTargets) as exc:
        evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    msg = str(exc.value)
    assert "  not a test" in msg
    for line in ("coordinator/tests/test_x.py", "b/test_z.py", "a/test_x.py::test_y"):
        assert f"  {line}" not in msg
    assert "file::test" in msg


def test_bare_files_with_comments_and_blanks_are_file_level_targets(tmp_path):
    p = tmp_path / "failing-tests.txt"
    p.write_text("# reds\n\nt/test_a.py\n   \n  # indented comment\nt/test_b.py\nweb/x.test.ts\na/test_x.py::test_y\n")
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert res.tests == (
        FailingTest("t/test_a.py", ""),
        FailingTest("t/test_b.py", ""),
        FailingTest("web/x.test.ts", ""),
        FailingTest("a/test_x.py", "test_y"),
    )


def test_many_bare_files_parse_without_refusal(tmp_path):
    p = tmp_path / "ids.txt"
    bare = [f"t/test_{i}.py" for i in range(12)]
    p.write_text("\n".join(bare))
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert [t.file for t in res.tests] == bare
    assert all(t.name == "" for t in res.tests)


def test_log_chatter_stays_usable_but_a_bare_test_path_refuses(tmp_path):
    p = tmp_path / "run.log"
    p.write_text("==== session ====\nFAILED a/test_x.py::test_y\n3 failed in 0.1s\n")
    assert evidence.parse_targets(TargetSpec(kind="file", path=str(p))).tests == (FailingTest("a/test_x.py", "test_y"),)
    p.write_text("==== session ====\nFAILED a/test_x.py::test_y\ncoordinator/tests/test_x.py\n")
    with pytest.raises(evidence.UnparsedTargets, match="coordinator/tests/test_x.py"):
        evidence.parse_targets(TargetSpec(kind="file", path=str(p)))


def test_json_failing_list_with_unparseable_item_refuses():
    with pytest.raises(evidence.UnparsedTargets, match="42"):
        evidence.parse_targets(TargetSpec(kind="file", path=str(FIX / "failing.json")))


def test_json_failing_list(tmp_path):
    p = tmp_path / "ok.json"
    p.write_text(
        '{"failing": ["pkg/tests/test_a.py::test_one",'
        ' {"file": "src/x.test.ts", "name": "x > y", "package": "web", "message": "boom"}]}'
    )
    res = evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    assert res.tests == (
        FailingTest("pkg/tests/test_a.py", "test_one"),
        FailingTest("src/x.test.ts", "x > y", "web", "boom"),
    )


def test_json_without_failing_raises(tmp_path):
    p = tmp_path / "a.json"
    p.write_text('{"exit": 0}')
    with pytest.raises(evidence.NoFailingTests):
        evidence.parse_targets(TargetSpec(kind="file", path=str(p)))


def test_zero_parsed_raises_never_empty_run(tmp_path):
    p = tmp_path / "junk.txt"
    p.write_text("nothing here\n")
    with pytest.raises(evidence.UnparsedTargets, match="nothing here"):
        evidence.parse_targets(TargetSpec(kind="file", path=str(p)))
    log = tmp_path / "quiet.log"
    log.write_text("all passed\n")
    with pytest.raises(evidence.NoFailingTests):
        evidence.parse_targets(TargetSpec(kind="file", path=str(log)))


def test_dir_falls_back_to_output_then_log_then_raises(tmp_path):
    with pytest.raises(evidence.NoFailingTests):
        evidence.parse_targets(TargetSpec(kind="dir", path=str(tmp_path)))
    (tmp_path / "z.log").write_text("FAILED a/test_l.py::t\n")
    assert evidence.parse_targets(TargetSpec(kind="dir", path=str(tmp_path))).tests[0].file == "a/test_l.py"
    (tmp_path / "x-output.txt").write_text("FAILED a/test_o.py::t\n")
    assert evidence.parse_targets(TargetSpec(kind="dir", path=str(tmp_path))).tests[0].file == "a/test_o.py"


def test_red_set_resolves_to_its_dir_or_refuses_naming_where(tmp_path):
    with pytest.raises(evidence.TargetRefused, match="state/red-set"):
        evidence.resolve_target("red-set", tmp_path)
    (tmp_path / "state" / "red-set").mkdir(parents=True)
    spec = evidence.resolve_target("red-set", tmp_path)
    assert spec == TargetSpec(kind="dir", path=str((tmp_path / "state" / "red-set").resolve()))


def test_file_path_form_still_resolves(tmp_path):
    f = tmp_path / "ids.txt"
    f.write_text("a/test_x.py::t\n")
    assert evidence.resolve_target("ids.txt", tmp_path).kind == "file"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("failing-tests: a/test_x.py::t1 a/test_x.py::t2", ["a/test_x.py::t1", "a/test_x.py::t2"]),
        ("failing-tests:\na/test_x.py::t[a b]\na/test_y.py::u\n", ["a/test_x.py::t[a b]", "a/test_y.py::u"]),
        ("failing-tests:", []),
        ("red-set", None),
        ("some/path.txt", None),
    ],
)
def test_inline_node_ids_decided_by_prefix(text, expected):
    assert evidence.inline_node_ids(text) == expected


def test_inline_ids_round_trip_through_the_one_parser(tmp_path):
    ids = ["a/test_x.py::t1", "a/test_y.py::t2"]
    path = evidence.write_inline_targets(ids, tmp_path / "run")
    spec = evidence.resolve_target(str(path), tmp_path)
    assert [t.file for t in evidence.parse_targets(spec).tests] == ["a/test_x.py", "a/test_y.py"]


@pytest.mark.parametrize("raw", ["failing-tests: a::b", "x" * 5000, "two\nlines"])
def test_unrecognised_targets_refuse_naming_all_four_forms(tmp_path, raw):
    with pytest.raises(evidence.TargetRefused) as info:
        evidence.resolve_target(raw, tmp_path)
    msg = str(info.value)
    for form in ("red-set", "backlog", "failing-tests:", "path to a file"):
        assert form in msg


@pytest.mark.parametrize("raw", ["nonsense-form", "  "])
def test_short_unrecognised_targets_refuse_naming_all_four_forms(tmp_path, raw):
    with pytest.raises(evidence.TargetRefused) as info:
        evidence.resolve_target(raw, tmp_path)
    msg = str(info.value)
    for form in ("red-set", "backlog", "failing-tests:", "path to a file"):
        assert form in msg
