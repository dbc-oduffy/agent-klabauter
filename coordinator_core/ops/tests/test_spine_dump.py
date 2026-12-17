import pytest
import yaml

from coordinator_core.ops.spine_dump import (
    SpineDumper,
    SpineWriteRefused,
    assert_spine_parses,
    dump_spine_rows,
    render_spine_scalar,
    splice_spine,
)

INDICATOR_TEXTS = [
    "owed by this plan: the C6 memo",
    "see item #3 and x #y",
    "- leading dash",
    "? question",
    "{brace",
    "[bracket",
    "&anchor",
    "*alias",
    "!tag",
    "|pipe",
    ">fold",
    "'single",
    '"double',
    "%percent",
    "trailing colon:",
    "a: b # c",
]


@pytest.mark.parametrize("text", INDICATOR_TEXTS)
def test_row_text_round_trips(text):
    rows = [{"id": "C0", "acceptance": text, "disposition_detail": text}]
    assert yaml.safe_load(dump_spine_rows(rows)) == rows
    assert assert_spine_parses(dump_spine_rows(rows)) == rows


@pytest.mark.parametrize("text", INDICATOR_TEXTS)
def test_render_spine_scalar_round_trips_inline(text):
    rendered = render_spine_scalar(text)
    assert "\n" not in rendered
    assert yaml.safe_load(f"- id: C0\n  detail: {rendered}\n") == [{"id": "C0", "detail": text}]


def test_render_spine_scalar_multiline_stays_one_line():
    rendered = render_spine_scalar("a: b\nc #d")
    assert "\n" not in rendered
    assert yaml.safe_load(f"k: {rendered}") == {"k": "a: b\nc #d"}


def test_multiline_body_is_literal_block_and_shared_list_has_no_anchors():
    shared = [{"chunk": "C0"}]
    out = dump_spine_rows([{"id": "C1", "body": "one\ntwo\n", "depends_on": shared},
                           {"id": "C2", "depends_on": shared}])
    assert "|" in out and "&id" not in out and "*id" not in out


def test_dumper_is_a_subclass_not_the_shared_safedumper():
    assert SpineDumper is not yaml.SafeDumper
    assert yaml.safe_dump("a\nb") == yaml.dump("a\nb", Dumper=yaml.SafeDumper)
    assert "|" not in yaml.safe_dump("a\nb")


def test_bypass_body_is_refused_by_splice():
    bad = "- id: C0\n  acceptance: owed by this plan: the C6 memo"
    old = "head\n" + "x" * 3 + "\ntail"
    with pytest.raises(SpineWriteRefused, match="line 2"):
        splice_spine(old, (5, 8), bad)


def test_non_list_and_non_mapping_bodies_refused():
    with pytest.raises(SpineWriteRefused):
        assert_spine_parses("id: C0\n")
    with pytest.raises(SpineWriteRefused):
        assert_spine_parses("- just a string\n")


def test_splice_replaces_span_when_valid():
    old = "pre\nOLD\npost"
    new = splice_spine(old, (4, 7), "- id: C0\n")
    assert new == "pre\n- id: C0\n\npost"


def test_crlf_document_splices_and_refuses():
    src = "## Tasks\r\n\r\n```yaml plan-tasks\r\n- id: C0\r\n  title: a\r\n```\r\n"
    start = src.index("- id: C0")
    span = (start, src.index("```\r\n", start))
    good = dump_spine_rows([{"id": "C0", "title": "x: y # z"}]).replace("\n", "\r\n")
    out = splice_spine(src, span, good)
    assert out.startswith(src[:start]) and out.endswith("```\r\n")
    assert yaml.safe_load(out[start : out.index("```\r\n", start)]) == [{"id": "C0", "title": "x: y # z"}]
    with pytest.raises(SpineWriteRefused):
        splice_spine(src, span, "- id: C0\r\n  title: a: b\r\n")


def test_crlf_body_parses_directly():
    assert assert_spine_parses("- id: C0\r\n  title: a\r\n") == [{"id": "C0", "title": "a"}]
    with pytest.raises(SpineWriteRefused, match="line 2"):
        assert_spine_parses("- id: C0\r\n  title: a: b\r\n")
