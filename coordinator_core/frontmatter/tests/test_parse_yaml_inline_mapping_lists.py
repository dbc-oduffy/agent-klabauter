"""parse_yaml reads inline mappings held in block and inline lists as PyYAML does."""

import pytest
import yaml

from coordinator_core.frontmatter.schema_validate import (
    _coerce_dates_to_strings,
    main,
    parse_yaml,
)


@pytest.mark.parametrize(
    "text",
    [
        "k:\n  - {id: x, status: y}\n  - {id: z, status: w}\n",
        "k: [{id: x}, {id: y}]\n",
        "k: [{id: x, status: y}, {id: z, status: w}]\n",
        'k:\n  - {id: x, text: "a, b"}\n',
        "k: [{id: x, text: 'a, b'}, {id: y, text: \"c}, d\"}]\n",
        "k: ['it''s, here', \"a, b\", c]\n",
        "k:\n  - {id: x, on: 2026-12-22, n: {m: [1, 2]}}\n",
        "k: [{d: [2026-12-22]}, plain]\n",
        "k:\n  - {id: x, t: don't}  # trailing, comment\n",
        "k: [{t: don't, u: 1}, {t: won't}]\n",
        "k: [{t: see:'x, u: 1}]\n",
        "k: [{\"t\":'a, b'}]\n",
    ],
)
def test_matches_pyyaml_with_dates_as_strings(text):
    assert parse_yaml(text) == _coerce_dates_to_strings(yaml.safe_load(text))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("k: [a, b]\n", ["a", "b"]),
        ("k: [don't, stop]\n", ["don't", "stop"]),
        ('k: ["a, b]\n', ['"a', "b"]),
        ('k: ["a" b, c]\n', ['"a" b', "c"]),
        ("k: [[a, b], c]\n", ["[a", "b]", "c"]),
        ("k: [x{a, b}]\n", ["x{a", "b}"]),
        ("k: [{a: [, b}]\n", ["{a: [", "b}"]),
        ("k:\n  - {a: [}\n", ["{a: [}"]),
        ("k:\n  - {a: 1} tail\n", ["{a: 1} tail"]),
        ("k:\n  - {d: 2026-02-30}\n", ["{d: 2026-02-30}"]),
    ],
)
def test_text_that_is_not_an_inline_mapping_reads_as_before(text, expected):
    assert parse_yaml(text) == {"k": expected}


@pytest.mark.parametrize("text", ["k: [a, ]\n", "k: [{a: 1}, ]\n", "k: [, a]\n"])
def test_empty_inline_item_still_raises(text):
    with pytest.raises(ValueError, match="malformed inline list"):
        parse_yaml(text)


_PLAN = """---
title: "Inline mapping probe"
created: 2026-12-22
author: probe
status: draft
{fields}---

# Inline mapping probe
"""

_FIELDS = (
    "wiring:\n"
    '  - {id: a, status: not_built, produces: ["x, y"]}\n'
    "capabilities: []\n"
    "gated_exit_criteria: ["
    + ", ".join(
        f'{{brightline: {name}, statement: "one, two", met: false}}'
        for name in (
            "work-proportionate-to-question",
            "multi-os-first-class",
            "no-single-machine-assumptions",
            "work-vs-question-ratio",
            "right-not-merely-working",
        )
    )
    + "]\n"
)


def test_lint_entry_point_accepts_both_list_forms(tmp_path, capsys):
    plan = tmp_path / "docs" / "plans" / "2026-12-22-probe.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_PLAN.format(fields=_FIELDS), encoding="utf-8", newline="\n")
    code = main(["--root", str(tmp_path), "--file", str(plan)])
    out = capsys.readouterr().out
    assert (code, "valid [plan]" in out) == (0, True), out
