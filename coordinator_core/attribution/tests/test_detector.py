from coordinator_core.attribution import (
    is_exempt_path,
    scan_text,
    strip_review_annotations,
)


def test_review_colon_shape_detected():
    text = "// Review: code-reviewer (Finding 3) — regression guard for the 403 path"
    assert scan_text(text, "src/handler.ts")


def test_persona_fnum_shape_detected():
    text = "# the Staff Engineer F1: guard against X"
    assert scan_text(text, "engine/foo.py")


def test_per_finding_paren_detected():
    text = "clamp the retry budget (per staff-eng finding 4)"
    assert scan_text(text, "engine/foo.py")


def test_review_corrected_detected():
    text = "# REVIEW-CORRECTED: widen the timeout"
    assert scan_text(text, "engine/foo.py")


def test_break_class_bare_doctrine_not_flagged():
    text = "# Break-class defects are fixed by default, not deferred."
    assert scan_text(text, "engine/foo.py") == []


def test_break_class_with_attribution_flagged():
    text = "# BREAK-CLASS per the Staff Engineer — fix before merge"
    assert scan_text(text, "engine/foo.py")


def test_bare_common_word_persona_not_flagged():
    text = "# the Game Dev Reviewer the cat walked across the keyboard during the demo"
    assert scan_text(text, "engine/foo.py") == []


def test_bare_yk_acronym_not_flagged():
    text = "# the VP-Product Reviewer is a units abbreviation used in the legacy import format"
    assert scan_text(text, "engine/foo.py") == []


def test_bare_review_word_not_flagged():
    text = "# This function performs a final review of the input before dispatch."
    assert scan_text(text, "engine/foo.py") == []


def test_bare_finding_word_not_flagged():
    text = "# The scanner reports its finding to the caller."
    assert scan_text(text, "engine/foo.py") == []


def test_exempt_path_state():
    text = "# Review: the Staff Engineer (Finding 3) — kept intentionally"
    assert scan_text(text, "state/handoffs/2026-09-25-note.md") == []


def test_exempt_path_docs_plans():
    text = "# Review: the Staff Engineer (Finding 3)"
    assert scan_text(text, "docs/plans/2026-09-25-plan.md") == []


def test_is_exempt_path_wiki():
    assert is_exempt_path("docs/wiki/some-topic.md")


def test_is_exempt_path_source_not_exempt():
    assert not is_exempt_path("src/handler.ts")


def test_is_exempt_path_no_longer_over_exempts_substring_match():
    # Anchored to repo-root prefixes only -- "sidecar" as a substring
    # anywhere in the path must no longer exempt it (the old check wrongly
    # exempted 54 tracked non-md source files this way).
    assert not is_exempt_path("coordinator/bin/provision-sidecar.py")


def test_is_exempt_path_state_prefix():
    assert is_exempt_path("state/x.py")


def test_is_exempt_path_docs_reference_md_still_exempt_via_extension():
    assert is_exempt_path("docs/reference/x.md")


def test_is_exempt_path_attribution_package_itself():
    assert is_exempt_path("coordinator_core/attribution/patterns.py")


def test_is_exempt_path_generated_snippet_mirrors():
    assert is_exempt_path("coordinator/schemas/subagent-catering-resolution.json")
    assert is_exempt_path("coordinator/tests/baselines/composed-message-budget.json")
    assert not is_exempt_path("coordinator/tests/test_compose_review_wave.py")


def test_is_exempt_path_windows_separator_state_prefix():
    assert is_exempt_path("state\\handoffs\\2026-09-25-note.md")


def test_is_exempt_path_windows_separator_non_exempt_source():
    assert not is_exempt_path("coordinator_core\\bin\\provision-sidecar.py")


def test_review_colon_namespaced_form_detected():
    text = "Review: coordinator:code-reviewer — x"
    assert scan_text(text, "a.py")


def test_quoted_review_leg_label_is_not_attribution():
    assert not scan_text("label: 'review:coordinator:code-reviewer'", "emit.py")
    assert not scan_text('_earns("emit", "review:coordinator:test-runner", "x")', "a.py")


def test_review_colon_paren_finding_trailer_detected():
    text = "Review: code-reviewer (Finding 3)"
    assert scan_text(text, "a.py")


def test_review_colon_paren_f_trailer_detected():
    text = "Review: code-reviewer (F1)"
    assert scan_text(text, "a.py")


def test_review_colon_paren_multi_f_trailer_detected():
    text = "Review: code-reviewer (F1, F2)"
    assert scan_text(text, "a.py")


def test_review_colon_paren_dated_f_trailer_detected():
    text = "Review: code-reviewer (2026-09-25 F3)"
    assert scan_text(text, "a.py")


def test_review_colon_bare_doctrine_break_class_not_flagged():
    text = "# Break-class defects are fixed by default."
    assert scan_text(text, "a.py") == []


def test_strip_review_annotations_drops_html_comment_line():
    text = "keep this\n<!-- Review: coordinator:eng-director (finding 7) -->\nkeep that\n"
    assert strip_review_annotations(text) == "keep this\nkeep that\n"


def test_strip_review_annotations_drops_hash_comment_line():
    text = "before\n# Review: code-reviewer (Finding 3)\nafter\n"
    assert strip_review_annotations(text) == "before\nafter\n"


def test_strip_review_annotations_leaves_other_lines_byte_identical():
    text = "line one\nline two — nothing to strip\n"
    assert strip_review_annotations(text) == text


def test_strip_review_annotations_leaves_mixed_content_line_alone():
    # A line carrying other content alongside a "# Review:" fragment is not
    # itself the whole-line annotation shape and must be left alone.
    text = "value = 1  # not a Review: annotation on its own line\n"
    assert strip_review_annotations(text) == text


_T = "coordinator_core/ops/tests/test_x.py"
_FIXTURE = 'X = """\n### Finding 3\n"""\n'


def test_fixture_string_in_test_file_not_flagged():
    from coordinator_core.attribution import scan_added_lines

    assert scan_text(_FIXTURE, _T) == []
    assert scan_added_lines(_FIXTURE, None, _T) == []


def test_fixture_string_in_non_test_file_still_flagged():
    assert scan_text(_FIXTURE, "coordinator_core/ops/x.py")


def test_comment_in_test_file_flagged():
    assert scan_text("# Finding 3\nX = 1\n", _T)


def test_docstring_in_test_file_flagged():
    assert scan_text('def t():\n    """Finding 3"""\n', _T)


def test_comment_after_string_flagged():
    assert scan_text('x = "a"  # per review F3\n', _T)


def test_unparseable_test_file_flagged():
    assert scan_text('X = """\n### Finding 3\n"""\ndef (:\n', _T)


def test_single_line_literal_not_flagged():
    assert scan_text('x = "### Finding 2"\n', _T) == []


def test_repeated_line_in_docstring_not_hidden_by_fixture_copy():
    from coordinator_core.attribution import scan_added_lines

    old = _FIXTURE
    new = _FIXTURE + 'def t():\n    """\n### Finding 3\n    """\n'
    assert scan_added_lines(new, old, _T)


def test_form_feed_in_fixture_string_not_flagged():
    from coordinator_core.attribution import scan_added_lines

    text = 'X = """\x0c\n### Finding 3\n"""\n'
    assert scan_text(text, _T) == []
    assert scan_added_lines(text, None, _T) == []

_DIFF_HEADERS = "--- a/example.py\n+++ b/example.py\n"


def _review_line_numbers(text, path, old_text=None):
    from coordinator_core.attribution import scan_added_lines

    return [match.line_no for match in scan_added_lines(text, old_text, path)]


def test_recorded_diff_checks_plus_lines_but_not_context_or_removals():
    diff = (
        "--- a/example.py\n"
        "+++ b/example.py\n"
        "@@ -1,3 +1,3 @@ description\n"
        " # Review: code-reviewer\n"
        "-# Finding 1\n"
        "+# Finding 2\n"
        " retained\n"
        "@@ -9 +9 @@\n"
        "-# Finding 3\n"
        "\\ No newline at end of file\n"
        "+# Finding 4\n"
    )
    for path in (r"runs\work.diff", "runs/work.patch"):
        for newline in ("\n", "\r\n"):
            assert _review_line_numbers(diff.replace("\n", newline), path) == [6, 11]
    assert _review_line_numbers(diff, "runs/work.txt") == [4, 5, 6, 9, 11]


def test_recorded_diff_checks_lines_outside_completed_hunks():
    diff = (
        " # Finding 1\n"
        + _DIFF_HEADERS
        + "@@ -1,2 +1 @@\n"
        " # Finding 2\n"
        "-# Finding 3\n"
        "diff --git a/next.py b/next.py\n"
        "-# Finding 4\n"
        + _DIFF_HEADERS
        + "@@ -4 +4 @@\n"
        "-# Finding 5\n"
        "+# Finding 6\n"
    )
    assert _review_line_numbers(diff, "work.patch") == [1, 8, 13]


def test_recorded_diff_checks_lines_in_malformed_hunks():
    for header, lines in (
        ("@@ -1,2 +1,2 @@", [" # Finding 1", "-# Finding 2", "diff --git a/x b/x"]),
        ("@@ -1,1 +1,2 @@", [" # Finding 1", "-# Finding 2", "+ok"]),
        ("@@ -1 +1 @@", ["-# Finding 1", "+ok", "-extra"]),
        ("@@ -1 +1 @@", ["-# Finding 1", "+ok", " surplus"]),
        ("@@ -1 +1 @@", ["-# Finding 1", "+ok", "+extra"]),
        ("@@ -1 +1 @@", ["-# Finding 1", "+ok", "\\ No newline at end of file", "\\ No newline at end of file"]),
        ("@@ -bad +1 @@", ["-# Finding 1", "+ok"]),
        ("@@ -0 +1 @@", ["-# Finding 1", "+ok"]),
        ("@@ -1 +1 @@", ["\\ No newline at end of file", "-# Finding 1", "+ok"]),
        ("@@ -1 +1 @@", ["-# Finding 1"]),
        ("@@ -1 +1 @@", ["-# Finding 1\v+ok"]),
    ):
        diff = _DIFF_HEADERS + "\n".join([header, *lines, ""])
        expected = [i for i, line in enumerate(diff.splitlines(), 1) if "# Finding" in line]
        assert _review_line_numbers(diff, "work.diff") == expected


def test_recorded_diff_keeps_eligible_duplicate_attribution_visible():
    from collections import Counter

    line = " # Finding 1"
    old = _DIFF_HEADERS + "@@ -1,2 +1 @@\n" + line + "\n-obsolete\n"
    new = old + "\n" + line + "\n"
    assert _review_line_numbers(old, "work.diff", old) == []
    assert _review_line_numbers(new, "work.diff", old) == [7]
    assert _review_line_numbers(new, "work.diff", Counter(old.splitlines())) == [7]


def test_incomplete_file_pair_cannot_hide_a_match():
    body = "@@ -1 +1 @@\n-# Finding 1\n+ok\n"
    for pre in ("", "plain text\n", "--- a/x\n", "--- \n+++ b/x\n", "--- a/x\n+++ b/x\nprose\n"):
        assert _review_line_numbers(pre + body, "example.diff") == [pre.count("\n") + 2]


def test_counted_new_file_and_deleted_file_next_to_each_other():
    text = (
        "--- a/x\n+++ /dev/null\n@@ -1 +0,0 @@\n-# Finding 1\n"
        "--- /dev/null\n+++ b/x\n@@ -0,0 +1 @@\n+# Finding 2\n"
    )
    assert _review_line_numbers(text, "example.patch") == [8]


def test_format_patch_signature_ends_a_complete_hunk_only():
    body = _DIFF_HEADERS + "@@ -1,2 +1 @@\n # Finding 1\n-removed\n"
    trailer = "-- \n2.49.0\n"
    assert _review_line_numbers(body + trailer, "work.patch") == []
    assert _review_line_numbers(body + trailer + "# Finding 2\n", "work.patch") == [8]
    assert _review_line_numbers(body + "-- extra\n2.49.0\n", "work.patch") == [4]
    assert _review_line_numbers(body.replace("-1,2", "-1,4") + trailer, "work.patch") == [4]
